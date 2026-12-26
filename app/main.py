"""FastAPI entrypoint for NetChat (Phase 1B: Socket lifecycle panel).

Starts the threaded raw TCP server on startup and exposes REST + WebSocket
endpoints so the browser lifecycle panel can watch socket events in real time.
"""

import asyncio
import base64
from collections import deque
from contextlib import asynccontextmanager
import csv
import hashlib
import hmac
import io
from pathlib import Path
import hashlib
import json
import re
import secrets
import socket
import threading
import time
from typing import Any
from urllib.parse import urlparse
import uuid

try:  # Optional Brotli compression when package is installed
    import brotli as _brotli
except ImportError:  # pragma: no cover - gzip remains always enabled
    _brotli = None

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app import backlog_lab, config as _config, db, flags, linkpreview, netstats, nettools, observability
from app.flags import require_flag
from app.security_rls import require_conv_member, require_file_access, require_message_access
from app.security_webhooks import require_verified_webhook
from app.config import (
    ADMIN_BOOTSTRAP,
    ADMIN_PASSWORD,
    ADMIN_USERNAME,
    BACKLOG,
    ENABLE_LAB,
    ENABLE_NETWORK_TOOLS,
    ENABLE_TCP_SERVER,
    FRONTEND_ORIGINS,
    HOST,
    MOD_PASSWORD,
    TCP_PORT,
    WEB_PORT,
)
from app.crypto import load_or_create_server_key
from app.db import init_db
from app.events import get_app_logs, get_events, log_app, subscribe, unsubscribe
from app.filetransfer import (
    INLINE_SAFE_MIMES,
    apply_cloudinary_transforms,
    cleanup_stale_parts,
    create_cloud_signed_url,
    create_signed_file_token,
    file_manager,
    verify_signed_file_token,
)
from app.hub import DEFAULT_ROOM, Client, hub
from app.protocol import ProtocolError, build, parse
from app.tcp_server import start_server

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"

# In-memory role tokens: {token: {"role": "admin"|"moderator", "expires_at": float}}
_TOKEN_TTL_SECONDS = 8 * 3600
_admin_tokens: dict[str, dict[str, Any]] = {}
_tokens_lock = threading.Lock()

# Login brute-force lockout: 5 failures in 10 min -> 15 min lock
_LOGIN_WINDOW = 600.0
_LOGIN_MAX_FAILS = 5
_LOGIN_LOCK_SECONDS = 900.0
_login_failures: dict[str, list[float]] = {}
_login_locks: dict[str, float] = {}
_login_lock = threading.Lock()

# Recent WebSocket upgrade handshakes (max 20, never stores cookies/auth)
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_ALLOWED_WS_HEADERS = (
    "host",
    "origin",
    "upgrade",
    "connection",
    "sec-websocket-key",
    "sec-websocket-version",
    "user-agent",
)
_ws_upgrades: deque[dict[str, Any]] = deque(maxlen=20)
_ws_upgrades_lock = threading.Lock()


def _record_ws_upgrade(websocket: WebSocket, addr_str: str) -> None:
    """Record sanitized WebSocket upgrade headers and Sec-WebSocket-Accept."""
    hdrs: dict[str, str] = {}
    for name in _ALLOWED_WS_HEADERS:
        val = websocket.headers.get(name)
        if val is not None:
            hdrs[name] = val

    key = hdrs.get("sec-websocket-key", "")
    accept_val = ""
    if key:
        digest = hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()
        accept_val = base64.b64encode(digest).decode("ascii")

    record = {
        "ts": time.time(),
        "client_addr": addr_str,
        "path": "/ws",
        "status": "101 Switching Protocols",
        "headers": hdrs,
        "sec_websocket_key": key,
        "sec_websocket_accept": accept_val,
    }
    with _ws_upgrades_lock:
        _ws_upgrades.append(record)


class AdminLoginRequest(BaseModel):
    password: str


class BacklogLabRequest(BaseModel):
    backlog: int
    clients: int
    mode: str


class ReasonRequest(BaseModel):
    reason: str = ""


class MuteRequest(BaseModel):
    minutes: int = 10
    reason: str = ""


class TextRequest(BaseModel):
    text: str


class BanRequest(BaseModel):
    nickname: str
    reason: str = ""
    minutes: int | None = None


class RoomCreateRequest(BaseModel):
    name: str
    topic: str = ""
    locked: bool = False
    read_only: bool = False
    max_users: int = 0


class RoomPatchRequest(BaseModel):
    topic: str | None = None
    locked: bool | None = None
    read_only: bool | None = None
    max_users: int | None = None


class ConfirmRequest(BaseModel):
    confirm: str


class ReportResolveRequest(BaseModel):
    action: str = "none"  # "none", "delete_message", "mute_10m"


class WordFilterRequest(BaseModel):
    word: str
    action: str = "block"  # "block" or "mask"


class AnnounceRequest(BaseModel):
    text: str
    room: str = "all"
    pinned: bool = False


class RegisterRequest(BaseModel):
    username: str
    full_name: str
    display_name: str = ""
    password: str


class UserLoginRequest(BaseModel):
    username: str
    password: str


class ProfilePatchRequest(BaseModel):
    display_name: str | None = None
    full_name: str | None = None
    about: str | None = None
    avatar_color: int | None = None
    avatar_data: str | None = None


class ChangePasswordRequest(BaseModel):
    old: str
    new: str


class DeleteAccountRequest(BaseModel):
    password: str
    username: str


class ConversationThemeRequest(BaseModel):
    theme_id: str | None = None
    quick_emoji: str | None = None


class MessageEditRequest(BaseModel):
    content: str | None = None
    text: str | None = None
    envelope: dict[str, Any] | None = None


class MessageReactRequest(BaseModel):
    emoji: str


class MessageForwardRequest(BaseModel):
    target_conversation_ids: list[int]
    client_msg_ids: dict[int, str] | None = None
    envelopes: dict[int, dict[str, Any]] | None = None
    plaintext: str | None = None


class LinkPreviewRequest(BaseModel):
    url: str


class AlbumCreateRequest(BaseModel):
    album_name: str
    attachment_ids: list[str] = []


class PollCreateRequest(BaseModel):
    question: str
    options: list[str]
    allow_multiple: bool = False


class PollVoteRequest(BaseModel):
    option_ids: list[int]


class StoryCreateRequest(BaseModel):
    media_type: str = "text"
    media_url: str | None = None
    caption: str = ""
    bg_style: str = "gradient_blue"
    music_label: str = ""


class StoryReplyRequest(BaseModel):
    text: str


class NoteUpsertRequest(BaseModel):
    content: str


class EphemeralPatchRequest(BaseModel):
    vanish_mode: bool | None = None
    disappearing_sec: int | None = None
    clear_disappearing: bool = False


class E2eeBackupPutRequest(BaseModel):
    backup_version: int = 1
    kdf_salt_b64: str
    kdf_iterations: int
    iv_b64: str
    ciphertext_b64: str
    key_fingerprint: str = ""
    backup_type: str = "pin"


class AppLockConfigRequest(BaseModel):
    enabled: bool
    pin: str | None = None
    current_pin: str | None = None
    timeout_sec: int = 300


class AppLockVerifyRequest(BaseModel):
    pin: str


class DeviceRegisterRequest(BaseModel):
    platform: str = "web"
    device_name: str = "Web Browser"
    push_token: str | None = None
    identity_pub_key: str | None = None
    device_id: int | None = None


class GroupMembersRequest(BaseModel):
    user_ids: list[int]


class V1ConversationCreateRequest(BaseModel):
    type: str = "direct"  # "direct" or "group"
    user_id: int | None = None
    title: str | None = None
    name: str | None = None
    avatar_url: str | None = None
    description: str = ""
    avatar_color: int = 0
    member_ids: list[int] = []


class MemberPatchRequest(BaseModel):
    role: str | None = None
    nickname: str | None = None


class RelationshipRequest(BaseModel):
    target_user_id: int
    action: str | None = None
    status: str | None = None


class UserReportRequest(BaseModel):
    target_user_id: int | None = None
    conversation_id: int | None = None
    message_id: int | None = None
    reason: str = "other"
    details: str = ""


_user_auth_lock = threading.Lock()
_user_avail_hits: dict[str, list[float]] = {}
_register_hits: dict[str, list[float]] = {}
_user_login_failures: dict[str, list[float]] = {}
_user_login_locks: dict[str, float] = {}


def _parse_device_label(ua: str) -> str:
    s = (ua or "").lower()
    browser = "Browser"
    if "edg" in s:
        browser = "Edge"
    elif "chrome" in s:
        browser = "Chrome"
    elif "firefox" in s:
        browser = "Firefox"
    elif "safari" in s:
        browser = "Safari"
    elif "python" in s or "netchat-tcp" in s:
        return "TCP Client"
    os_name = "Unknown"
    if "windows" in s:
        os_name = "Windows"
    elif "android" in s:
        os_name = "Android"
    elif "iphone" in s or "ipad" in s:
        os_name = "iOS"
    elif "mac" in s:
        os_name = "macOS"
    elif "linux" in s:
        os_name = "Linux"
    return f"{browser} / {os_name}"


def require_user(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    """Authenticate Bearer user session token."""
    raw_token = ""
    if authorization and authorization.lower().startswith("bearer "):
        raw_token = authorization[7:].strip()
    res = db.get_session_by_token(raw_token)
    if res is None:
        raise HTTPException(status_code=401, detail="Invalid or expired session")
    sess, user = res
    return {
        "user": user,
        "session": sess,
        "token": raw_token,
        "token_hash": db.hash_session_token(raw_token),
    }



def _validate_nick_param(nickname: str) -> str:
    clean = (nickname or "").strip()
    if not (1 <= len(clean) <= 20) or any(ch.isspace() for ch in clean):
        raise HTTPException(status_code=400, detail="Invalid nickname format")
    return clean


def _validate_minutes(minutes: int | None) -> int | None:
    if minutes is None:
        return None
    if not (1 <= minutes <= 525600):
        raise HTTPException(status_code=400, detail="Minutes must be between 1 and 525600")
    return minutes


def _validate_reason(reason: str) -> str:
    clean = (reason or "").strip()
    if len(clean) > 200:
        raise HTTPException(status_code=400, detail="Reason must be at most 200 characters")
    return clean


def _extract_bearer(authorization: str | None) -> str | None:
    if not authorization:
        return None
    return (
        authorization[7:].strip()
        if authorization.lower().startswith("bearer ")
        else authorization.strip()
    )


def _get_token_session(token: str | None) -> dict[str, Any] | None:
    """Return session dict if token is valid and unexpired, else None."""
    if not token:
        return None
    now = time.time()
    with _tokens_lock:
        sess = _admin_tokens.get(token)
        if sess is None:
            return None
        if sess["expires_at"] <= now:
            del _admin_tokens[token]
            return None
        return dict(sess)


def _verify_admin_token(token: str | None) -> bool:
    """Return True if the token is valid (admin or moderator)."""
    return _get_token_session(token) is not None


def _require_admin_header(authorization: str | None = Header(default=None)) -> None:
    """Verify Authorization header for any valid admin/moderator session."""
    if not _verify_admin_token(_extract_bearer(authorization)):
        raise HTTPException(status_code=401, detail="Admin authentication required")


def require_role(*allowed_roles: str):
    """FastAPI dependency enforcing role matrix and auditing forbidden attempts."""

    def _dep(
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> dict[str, Any]:
        token = _extract_bearer(authorization)
        sess = _get_token_session(token)
        if sess is None:
            raise HTTPException(status_code=401, detail="Authentication required")
        ip = request.client.host if request.client else ""
        if sess["role"] not in allowed_roles:
            db.add_audit(
                sess["role"],
                sess["role"],
                "forbidden",
                target=request.url.path,
                detail=f"{request.method} {request.url.path}",
                ip=ip,
            )
            raise HTTPException(status_code=403, detail="Forbidden for your role")
        return {"token": token, "role": sess["role"], "expires_at": sess["expires_at"], "ip": ip}

    return _dep


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialize Sentry (if DSN set), DB pool/schema, RSA keys, heartbeat, and TCP server."""
    observability.init_sentry()
    init_db()
    load_or_create_server_key()
    cleanup_stale_parts(3600)
    hub.start_heartbeat()
    if ENABLE_TCP_SERVER:
        tcp_thread = threading.Thread(target=start_server, daemon=True, name="tcp-server")
        tcp_thread.start()
    try:
        yield
    finally:
        db.close_connections()


app = FastAPI(title="NetChat", lifespan=lifespan)

_STATIC_ROOT_RESOLVED = STATIC_DIR.resolve()
_ASSET_HASH_CACHE: dict[str, tuple[int, int, str]] = {}
_HTML_CACHE: dict[str, tuple[tuple[Any, ...], str, str]] = {}
_ASSET_URL_RE = re.compile(r'((?:href|src)=")(/static/[^"?#]+)(?:\?[^"]*)?(")')
_COMPRESSIBLE_PREFIXES = ("text/", "application/javascript", "application/json", "image/svg+xml")


def _asset_version(static_url: str) -> str:
    """Return short content SHA-256 hash cached by (mtime_ns, size) for a /static/* asset."""
    rel = static_url.removeprefix("/static/").lstrip("/")
    target = (STATIC_DIR / rel).resolve()
    try:
        if not target.is_relative_to(_STATIC_ROOT_RESOLVED) or not target.is_file():
            return ""
        st = target.stat()
    except OSError:
        return ""
    cached = _ASSET_HASH_CACHE.get(rel)
    if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return cached[2]
    digest = hashlib.sha256(target.read_bytes()).hexdigest()[:8]
    _ASSET_HASH_CACHE[rel] = (st.st_mtime_ns, st.st_size, digest)
    return digest


def _etag_matches(if_none_match: str | None, etag: str) -> bool:
    """RFC 9110 weak comparison for If-None-Match header values."""
    if not if_none_match:
        return False
    norm_etag = etag.removeprefix("W/").strip()
    for part in if_none_match.split(","):
        tok = part.strip()
        if tok == "*":
            return True
        if tok.removeprefix("W/").strip() == norm_etag:
            return True
    return False


def _serve_versioned_html(filename: str, request: Request) -> Response:
    """Serve HTML with ?v=<hash> cache-busted /static/* URLs, ETag, and 304 support."""
    path = STATIC_DIR / filename
    raw_bytes = path.read_bytes()
    st = path.stat()
    raw_html = raw_bytes.decode("utf-8")

    versions: dict[str, str] = {}

    def _repl(match: re.Match[str]) -> str:
        prefix, url, suffix = match.group(1), match.group(2), match.group(3)
        ver = _asset_version(url)
        if ver:
            versions[url] = ver
            return f"{prefix}{url}?v={ver}{suffix}"
        return match.group(0)

    cache_sig = (st.st_mtime_ns, st.st_size)
    cached = _HTML_CACHE.get(filename)
    # Recompute quickly if HTML or any referenced asset hash changed
    html_out = _ASSET_URL_RE.sub(_repl, raw_html)
    ver_sig = (cache_sig, tuple(sorted(versions.items())))
    if cached and cached[0] == ver_sig:
        etag = cached[1]
        html_out = cached[2]
    else:
        etag = f'W/"{hashlib.sha256(html_out.encode("utf-8")).hexdigest()[:16]}"'
        _HTML_CACHE[filename] = (ver_sig, etag, html_out)

    headers = {
        "Cache-Control": "no-cache, must-revalidate",
        "ETag": etag,
        "Vary": "Accept-Encoding",
    }
    if _etag_matches(request.headers.get("if-none-match"), etag):
        return Response(status_code=304, headers=headers)
    return HTMLResponse(content=html_out, headers=headers)


@app.middleware("http")
async def static_cache_and_etag(request: Request, call_next):
    """Apply ETag/304 and immutable/revalidated Cache-Control headers for /static/*."""
    path = request.url.path
    if request.method in {"GET", "HEAD"} and path.startswith("/static/"):
        rel = path.removeprefix("/static/").lstrip("/")
        try:
            target = (STATIC_DIR / rel).resolve()
            is_valid = target.is_relative_to(_STATIC_ROOT_RESOLVED) and target.is_file()
        except OSError:
            is_valid = False
        if is_valid:
            st = target.stat()
            etag = f'W/"{st.st_mtime_ns:x}-{st.st_size:x}"'
            is_versioned = bool(request.query_params.get("v"))
            cache_ctrl = (
                "public, max-age=31536000, immutable"
                if is_versioned
                else "public, max-age=3600, stale-while-revalidate=86400"
            )
            if _etag_matches(request.headers.get("if-none-match"), etag):
                return Response(
                    status_code=304,
                    headers={"ETag": etag, "Cache-Control": cache_ctrl, "Vary": "Accept-Encoding"},
                )
            response = await call_next(request)
            response.headers["ETag"] = etag
            response.headers["Cache-Control"] = cache_ctrl
            response.headers.setdefault("Vary", "Accept-Encoding")
            return response
    return await call_next(request)


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    extra_origins: list[str] = [*FRONTEND_ORIGINS]
    supa_url = (_config.SUPABASE_URL or "").strip()
    if supa_url:
        parsed_supa = urlparse(supa_url)
        if parsed_supa.scheme and parsed_supa.netloc:
            extra_origins.append(f"{parsed_supa.scheme}://{parsed_supa.netloc}")
    if (_config.CLOUDINARY_CLOUD_NAME or "").strip():
        extra_origins.append("https://res.cloudinary.com")
    connect_src = " ".join(["'self'", "ws:", "wss:", *extra_origins])
    media_src = " ".join(["'self'", "blob:", *extra_origins])
    img_src = " ".join(["'self'", "data:", "blob:", *extra_origins])
    response.headers.setdefault(
        "Content-Security-Policy",
        f"default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        f"font-src 'self' https://fonts.gstatic.com; img-src {img_src}; media-src {media_src}; connect-src {connect_src};",
    )
    return response


if _brotli is not None:  # Optional Brotli negotiation (prefers br over gzip when installed)
    @app.middleware("http")
    async def optional_brotli_compression(request: Request, call_next):
        response = await call_next(request)
        if (
            request.url.path == "/health"
            or "content-encoding" in response.headers
            or "br" not in (request.headers.get("accept-encoding") or "").lower()
            or response.status_code in {204, 304}
        ):
            return response
        ctype = (response.headers.get("content-type") or "").lower()
        if not any(ctype.startswith(p) for p in _COMPRESSIBLE_PREFIXES):
            return response
        body_chunks = [chunk async for chunk in response.body_iterator]
        raw = b"".join(body_chunks)
        if len(raw) < 500:
            return Response(content=raw, status_code=response.status_code, headers=dict(response.headers))
        comp = _brotli.compress(raw, quality=4)
        hdrs = dict(response.headers)
        hdrs.pop("content-length", None)
        hdrs["Content-Encoding"] = "br"
        hdrs["Vary"] = "Accept-Encoding"
        return Response(content=comp, status_code=response.status_code, headers=hdrs)


app.add_middleware(
    CORSMiddleware,
    allow_origins=FRONTEND_ORIGINS,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)
# Outermost gzip compression fallback (handles JS/CSS/HTML/JSON >= 500B when br is absent)
app.add_middleware(GZipMiddleware, minimum_size=500, compresslevel=6)


@app.middleware("http")
async def attach_request_id(request: Request, call_next):
    """Attach a correlation X-Request-ID header for structured error logs and Sentry."""
    incoming = (request.headers.get("x-request-id") or "").strip()
    req_id = incoming[:64] if (incoming and incoming.replace("-", "").replace("_", "").isalnum()) else uuid.uuid4().hex[:16]
    request.state.request_id = req_id
    response = await call_next(request)
    response.headers.setdefault("X-Request-ID", req_id)
    return response


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """Capture unexpected errors with structured JSON log + Sentry without leaking stack traces."""
    req_id = str(getattr(request.state, "request_id", "") or uuid.uuid4().hex[:16])
    observability.emit_json_error(
        request_id=req_id,
        method=request.method,
        path=request.url.path,
        exc=exc,
        status_code=500,
    )
    observability.capture_exception(exc, request_id=req_id)
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error", "request_id": req_id},
        headers={"X-Request-ID": req_id},
    )


def _is_ws_origin_allowed(websocket: WebSocket) -> bool:
    """Enforce FRONTEND_ORIGINS or same-host Origin on WebSocket handshakes."""
    if not FRONTEND_ORIGINS:
        return True
    origin = (websocket.headers.get("origin") or "").strip().rstrip("/")
    if not origin:
        return False
    if origin in FRONTEND_ORIGINS:
        return True
    host = (websocket.headers.get("host") or "").strip()
    return bool(host and urlparse(origin).netloc == host)


# Serve static assets (CSS, JS, HTML) from /static
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/health")
def health(deep: int = Query(default=0)):
    """Fast DB-free liveness check; pass ?deep=1 for a SELECT 1 readiness check."""
    if deep:
        if db.check_db():
            return {"status": "ok", "db": "ok"}
        return JSONResponse(status_code=503, content={"status": "degraded", "db": "unreachable"})
    return {"status": "ok"}


@app.get("/ready")
def ready():
    """Deep readiness probe for Render: verifies live DB connectivity via SELECT 1."""
    if db.check_db():
        return {"status": "ok", "db": "ok"}
    return JSONResponse(status_code=503, content={"status": "degraded", "db": "unreachable"})


class FlagToggleRequest(BaseModel):
    enabled: bool


class ClientErrorReport(BaseModel):
    name: str = "Error"
    message: str = ""
    source: str = ""
    line: int = 0


_client_err_hits: dict[str, list[float]] = {}
_client_err_lock = threading.Lock()


@app.get("/api/flags")
def api_get_flags() -> dict[str, dict[str, bool]]:
    """Return effective runtime feature flags for UI gating."""
    return {"flags": flags.get_all_flags()}


@app.patch("/api/admin/flags/{flag_name}")
def api_admin_toggle_flag(
    flag_name: str,
    body: FlagToggleRequest,
    _admin: dict[str, Any] = Depends(require_role("admin")),
) -> dict[str, Any]:
    """Toggle a feature flag override at runtime without redeploying."""
    try:
        return flags.set_flag_override(flag_name, body.enabled, updated_by=str(_admin.get("role") or "admin"))
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/client-errors")
def api_ingest_client_error(body: ClientErrorReport, request: Request) -> dict[str, bool]:
    """Rate-limited endpoint for sanitized frontend error reports."""
    ip = _client_ip(request)
    now = time.monotonic()
    with _client_err_lock:
        hits = [t for t in _client_err_hits.get(ip, []) if now - t < 60.0]
        if len(hits) >= 20:
            raise HTTPException(status_code=429, detail="Too many error reports")
        hits.append(now)
        _client_err_hits[ip] = hits
    req_id = str(getattr(request.state, "request_id", "") or "")
    observability.emit_client_error(body.model_dump(), request_id=req_id)
    return {"ok": True}


@app.get("/")
def chat_page(request: Request) -> Response:
    """Serve the browser chat UI with versioned static asset URLs."""
    return _serve_versioned_html("index.html", request)


@app.get("/lifecycle")
def lifecycle_page(request: Request) -> Response:
    """Serve the Socket Lifecycle Panel HTML page."""
    return _serve_versioned_html("lifecycle.html", request)


@app.get("/dashboard")
def dashboard_page(request: Request) -> Response:
    """Serve the Admin Network Dashboard HTML page."""
    return _serve_versioned_html("dashboard.html", request)


@app.get("/architecture")
def architecture_page(request: Request) -> Response:
    """Serve the NetChat architecture diagram page."""
    return _serve_versioned_html("architecture.html", request)


@app.get("/network-lab")
def network_lab_page(request: Request) -> Response:
    """Serve the admin-only Network Lab diagnostics page."""
    if not ENABLE_NETWORK_TOOLS:
        raise HTTPException(status_code=404, detail="Network tools disabled")
    return _serve_versioned_html("network-lab.html", request)


@app.get("/admin")
def admin_page(request: Request) -> Response:
    """Serve the NetChat Admin Panel HTML page."""
    return _serve_versioned_html("admin.html", request)


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


@app.get("/api/auth/username-available")
def auth_username_available(request: Request, u: str = Query(default="")) -> dict[str, Any]:
    """Check if username is valid and available (rate limited per IP)."""
    ip = _client_ip(request)
    now = time.monotonic()
    with _user_auth_lock:
        hits = [t for t in _user_avail_hits.get(ip, []) if now - t < 60]
        if len(hits) >= 30:
            raise HTTPException(status_code=429, detail="Too many requests")
        hits.append(now)
        _user_avail_hits[ip] = hits

    try:
        db.validate_username(u)
    except ValueError as exc:
        return {"available": False, "reason": str(exc)}
    avail = db.is_username_available(u)
    return {"available": avail, "reason": "" if avail else "Username is already taken."}


@app.post("/api/auth/register")
def auth_register(body: RegisterRequest, request: Request) -> dict[str, Any]:
    """Register a new user account and return {token, user}."""
    ip = _client_ip(request)
    now = time.monotonic()
    with _user_auth_lock:
        hits = [t for t in _register_hits.get(ip, []) if now - t < 3600]
        if len(hits) >= 5:
            raise HTTPException(status_code=429, detail="Registration rate limit exceeded. Try again later.")

    role = "user"
    if (
        ADMIN_BOOTSTRAP
        and ADMIN_USERNAME
        and body.username.strip().lower() == ADMIN_USERNAME.lower()
    ):
        role = "admin"

    try:
        user = db.create_user(
            body.username,
            body.full_name,
            body.display_name,
            body.password,
            role=role,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    with _user_auth_lock:
        hits = [t for t in _register_hits.get(ip, []) if now - t < 3600]
        hits.append(now)
        _register_hits[ip] = hits

    ua = request.headers.get("user-agent", "")
    token, _ = db.create_session(user["id"], _parse_device_label(ua), ip)
    log_app("INFO", f"New user registered: {user['username']} (role={role})")
    return {"token": token, "user": user}


@app.post("/api/auth/login")
def auth_login(body: UserLoginRequest, request: Request) -> dict[str, Any]:
    """Authenticate a user and return {token, user}."""
    ip = _client_ip(request)
    u_key = f"user:{body.username.strip().lower()}"
    ip_key = f"ip:{ip}"
    now = time.monotonic()

    with _user_auth_lock:
        for k in (ip_key, u_key):
            until = _user_login_locks.get(k, 0.0)
            if until > now:
                retry_after = int(until - now) + 1
                return JSONResponse(
                    status_code=429,
                    content={"detail": "Too many failed login attempts.", "retry_after": retry_after},
                )

    user, err = db.authenticate_user(body.username, body.password)
    if user is None:
        time.sleep(0.2)
        with _user_auth_lock:
            for k in (ip_key, u_key):
                fails = [t for t in _user_login_failures.get(k, []) if now - t < 900]
                fails.append(now)
                _user_login_failures[k] = fails
                if len(fails) >= 10:
                    _user_login_locks[k] = now + 900
        if err in {"Account is inactive or deleted", "This account is banned"}:
            raise HTTPException(status_code=403, detail=err)
        raise HTTPException(status_code=401, detail="Invalid username or password")

    with _user_auth_lock:
        _user_login_failures.pop(ip_key, None)
        _user_login_failures.pop(u_key, None)
        _user_login_locks.pop(ip_key, None)
        _user_login_locks.pop(u_key, None)

    if db.is_totp_enabled(int(user["id"])):
        challenge = db.create_totp_challenge(int(user["id"]), ttl_sec=300)
        return {
            "requires_2fa": True,
            "challenge_token": challenge,
            "user": {"id": user["id"], "username": user["username"]},
        }

    ua = request.headers.get("user-agent", "")
    token, _ = db.create_session(user["id"], _parse_device_label(ua), ip)
    return {"token": token, "user": user}


class TotpCodeRequest(BaseModel):
    code: str


class Login2faRequest(BaseModel):
    challenge_token: str
    code: str


_totp_guard = threading.Lock()
_totp_failures: dict[str, list[float]] = {}
_totp_locks: dict[str, float] = {}


@app.post("/api/auth/login/2fa")
def auth_login_2fa(body: Login2faRequest, request: Request) -> dict[str, Any]:
    """Complete login for a 2FA-enabled user using a 6-digit TOTP or recovery code."""
    ip = _client_ip(request)
    c_key = f"ip:{ip}"
    now = time.monotonic()
    with _totp_guard:
        if _totp_locks.get(c_key, 0.0) > now:
            raise HTTPException(status_code=429, detail="Too many failed 2FA attempts. Try again shortly.")
    try:
        user, method = db.consume_totp_challenge(body.challenge_token, body.code)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except PermissionError as exc:
        with _totp_guard:
            fails = [t for t in _totp_failures.get(c_key, []) if now - t < 300.0]
            fails.append(now)
            _totp_failures[c_key] = fails
            if len(fails) >= 5:
                _totp_locks[c_key] = now + 60.0
                raise HTTPException(status_code=429, detail="Too many failed 2FA attempts. Locked for 60s.") from exc
        raise HTTPException(status_code=401, detail=str(exc)) from exc

    with _totp_guard:
        _totp_failures.pop(c_key, None)
        _totp_locks.pop(c_key, None)

    ua = request.headers.get("user-agent", "")
    token, _ = db.create_session(user["id"], _parse_device_label(ua), ip)
    return {"token": token, "user": user, "method": method}


@app.get("/v1/security/2fa")
def v1_2fa_status(ctx: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
    return db.get_totp_status(ctx["user"]["id"])


@app.post("/v1/security/2fa/setup")
def v1_2fa_setup(ctx: dict[str, Any] = Depends(require_user)) -> dict[str, str]:
    user = ctx["user"]
    return db.begin_totp_setup(int(user["id"]), str(user["username"]))


@app.post("/v1/security/2fa/enable")
def v1_2fa_enable(body: TotpCodeRequest, ctx: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
    try:
        return db.confirm_totp_setup(int(ctx["user"]["id"]), body.code)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


@app.post("/v1/security/2fa/disable")
def v1_2fa_disable(body: TotpCodeRequest, ctx: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
    try:
        disabled = db.disable_totp(int(ctx["user"]["id"]), body.code)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return {"ok": True, "enabled": False, "disabled": disabled}


@app.post("/v1/webhooks/cloudinary")
async def v1_webhook_cloudinary(
    request: Request,
    raw_body: bytes = Depends(require_verified_webhook),
) -> dict[str, Any]:
    """Receive signed Cloudinary/external webhook callbacks (HMAC-SHA256 + replay check)."""
    try:
        payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
    except (UnicodeDecodeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON webhook payload.") from exc
    event_type = str(payload.get("notification_type") or payload.get("event") or "unknown")[:64]
    log_app("INFO", f"Verified webhook received: {event_type}")
    return {"ok": True, "verified": True, "event": event_type}


@app.post("/api/auth/logout")
def auth_logout(ctx: dict[str, Any] = Depends(require_user)) -> dict[str, bool]:
    """Revoke the current session token."""
    db.delete_session_by_token(ctx["token"])
    return {"ok": True}


@app.post("/api/auth/logout-all")
def auth_logout_all(ctx: dict[str, Any] = Depends(require_user)) -> dict[str, bool]:
    """Revoke all sessions for the current user."""
    db.delete_all_sessions(ctx["user"]["id"])
    return {"ok": True}


@app.get("/api/auth/me")
def auth_me(ctx: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
    """Return the authenticated user's profile."""
    return ctx["user"]


@app.get("/api/auth/sessions")
def auth_sessions(ctx: dict[str, Any] = Depends(require_user)) -> list[dict[str, Any]]:
    """List active sessions for the authenticated user."""
    return db.list_user_sessions(ctx["user"]["id"], current_token_hash=ctx["token_hash"])


@app.delete("/api/auth/sessions/{session_id}")
def auth_delete_session(session_id: int, ctx: dict[str, Any] = Depends(require_user)) -> dict[str, bool]:
    """Revoke one of the current user's sessions."""
    removed = db.delete_session(ctx["user"]["id"], session_id)
    if not removed:
        raise HTTPException(status_code=404, detail="Session not found")
    return {"ok": True}


@app.patch("/api/me")
def me_patch(body: ProfilePatchRequest, ctx: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
    """Update current user's profile."""
    try:
        return db.update_user_profile(ctx["user"]["id"], body.model_dump(exclude_unset=True))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/me/change-password")
def me_change_password(body: ChangePasswordRequest, ctx: dict[str, Any] = Depends(require_user)) -> dict[str, bool]:
    """Change password and revoke all other sessions."""
    try:
        db.change_user_password(
            ctx["user"]["id"],
            body.old,
            body.new,
            keep_token_hash=ctx["token_hash"],
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True}


@app.get("/api/me/settings")
def me_get_settings(ctx: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
    """Return current user's privacy settings."""
    return db.get_user_settings(ctx["user"]["id"])


@app.put("/api/me/settings")
def me_put_settings(body: dict[str, Any], ctx: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
    """Update current user's privacy settings."""
    uid = ctx["user"]["id"]
    try:
        res = db.update_user_settings(uid, body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if "show_active" in body or "last_seen_visibility" in body:
        hub.refresh_presence_for_user(uid)
    return res


@app.post("/api/me/invite/regenerate")
def me_regen_invite(ctx: dict[str, Any] = Depends(require_user)) -> dict[str, str]:
    """Regenerate invite_code for current user."""
    return {"invite_code": db.regenerate_invite_code(ctx["user"]["id"])}


@app.delete("/api/me")
def me_delete_account(body: DeleteAccountRequest, ctx: dict[str, Any] = Depends(require_user)) -> dict[str, bool]:
    """Soft-delete and anonymize current user's account."""
    try:
        db.delete_user_account(ctx["user"]["id"], body.password, body.username)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True}


class DmCreateRequest(BaseModel):
    user_id: int


class ReadUpToRequest(BaseModel):
    up_to_id: int


_user_search_hits: dict[int, list[float]] = {}


class UserIdRequest(BaseModel):
    user_id: int


class NicknameRequest(BaseModel):
    nickname: str = ""


class BlockRequest(BaseModel):
    user_id: int
    also_report: bool = False


@app.get("/api/users/search")
def users_search(
    q: str = Query(default=""),
    ctx: dict[str, Any] = Depends(require_user),
) -> list[dict[str, Any]]:
    """Search discoverable active users (min 2 chars, rate limited 30/min per user)."""
    uid = ctx["user"]["id"]
    now = time.monotonic()
    with _user_auth_lock:
        hits = [t for t in _user_search_hits.get(uid, []) if now - t < 60]
        if len(hits) >= 30:
            raise HTTPException(status_code=429, detail="Search rate limit exceeded")
        hits.append(now)
        _user_search_hits[uid] = hits
    return db.search_discoverable_users(q, uid)


@app.get("/api/users/by-username/{username}")
def users_by_username(
    username: str,
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Return public profile card for username respecting discoverable and blocks."""
    card = db.get_public_profile_by_username(username, ctx["user"]["id"])
    if card is None:
        raise HTTPException(status_code=404, detail="User not found")
    return card


@app.get("/api/invites/{code}")
def invites_resolve(
    code: str,
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Resolve an invite code to a public profile card (rate limited 30/min)."""
    uid = ctx["user"]["id"]
    now = time.monotonic()
    with _user_auth_lock:
        hits = [t for t in _user_search_hits.get(uid, []) if now - t < 60]
        if len(hits) >= 30:
            raise HTTPException(status_code=429, detail="Invite lookup rate limit exceeded")
        hits.append(now)
        _user_search_hits[uid] = hits
    card = db.resolve_invite_code(code, uid)
    if card is None:
        raise HTTPException(status_code=404, detail="Invite link is invalid or expired")
    return card


@app.get("/api/contacts")
def contacts_list(ctx: dict[str, Any] = Depends(require_user)) -> list[dict[str, Any]]:
    """List contacts for the current user."""
    return db.list_contacts(ctx["user"]["id"])


@app.post("/api/contacts")
def contacts_add(body: UserIdRequest, ctx: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
    """Add a user to contacts and notify open sessions."""
    uid = ctx["user"]["id"]
    try:
        ct = db.add_contact(uid, body.user_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    hub.send_to_user(uid, {"type": "contact_updated", "user_id": body.user_id})
    return ct


@app.patch("/api/contacts/{contact_user_id}")
def contacts_patch_nickname(
    contact_user_id: int,
    body: NicknameRequest,
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Edit private contact nickname."""
    uid = ctx["user"]["id"]
    try:
        res = db.update_contact_nickname(uid, contact_user_id, body.nickname)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    hub.send_to_user(uid, {"type": "contact_updated", "user_id": contact_user_id})
    return res


@app.delete("/api/contacts/{contact_user_id}")
def contacts_delete(contact_user_id: int, ctx: dict[str, Any] = Depends(require_user)) -> dict[str, bool]:
    """Remove a contact."""
    uid = ctx["user"]["id"]
    ok = db.remove_contact(uid, contact_user_id)
    hub.send_to_user(uid, {"type": "contact_updated", "user_id": contact_user_id})
    return {"ok": ok}


@app.get("/api/blocks")
def blocks_list(ctx: dict[str, Any] = Depends(require_user)) -> list[dict[str, Any]]:
    """List users blocked by the current user."""
    return db.list_blocks(ctx["user"]["id"])


@app.post("/api/blocks")
def blocks_add(body: BlockRequest, ctx: dict[str, Any] = Depends(require_user)) -> dict[str, bool]:
    """Block a user (optionally also create a moderation report)."""
    uid = ctx["user"]["id"]
    try:
        db.add_block(uid, body.user_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if body.also_report:
        target = db.get_user_by_id(body.user_id)
        if target is not None:
            db.add_audit("user", ctx["user"]["username"], "user_report", target=target["username"], detail="Reported during block")
            hub.emit_admin_event("report_created", reported_nick=target["username"], reporter=ctx["user"]["username"], reason="blocked_and_reported")
    hub.send_to_user(uid, {"type": "block_updated", "user_id": body.user_id, "blocked": True})
    return {"ok": True}


@app.delete("/api/blocks/{blocked_id}")
def blocks_remove(blocked_id: int, ctx: dict[str, Any] = Depends(require_user)) -> dict[str, bool]:
    """Unblock a user."""
    uid = ctx["user"]["id"]
    ok = db.remove_block(uid, blocked_id)
    hub.send_to_user(uid, {"type": "block_updated", "user_id": blocked_id, "blocked": False})
    return {"ok": ok}


@app.post("/api/conversations/dm")
def conversations_create_dm(
    body: DmCreateRequest,
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Lazily return existing DM or create a new one."""
    try:
        conv = db.get_or_create_dm(ctx["user"]["id"], body.user_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return conv


@app.get("/api/conversations")
def conversations_list(
    ctx: dict[str, Any] = Depends(require_user),
) -> list[dict[str, Any]]:
    """List conversations for the authenticated user."""
    return db.list_user_conversations(ctx["user"]["id"], online_user_ids=hub.online_user_ids())


@app.get("/api/conversations/{conv_id}/messages")
def conversations_messages(
    conv_id: int,
    before_id: int | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=100),
    ctx: dict[str, Any] = Depends(require_user),
) -> list[dict[str, Any]]:
    """Cursor-paged messages (newest first) for a conversation."""
    require_conv_member(conv_id, ctx["user"]["id"])
    return db.get_conversation_messages(conv_id, ctx["user"]["id"], before_id=before_id, limit=limit)


@app.get("/api/conversations/{conv_id}/media")
def conversations_media(
    conv_id: int,
    kind: str = Query(default=""),
    before_id: int | None = Query(default=None),
    limit: int = Query(default=30, ge=1, le=100),
    ctx: dict[str, Any] = Depends(require_user),
) -> list[dict[str, Any]]:
    """Return shared media, files, or links in a conversation (membership checked)."""
    require_conv_member(conv_id, ctx["user"]["id"])
    return db.get_conversation_media(
        conv_id, ctx["user"]["id"], kind=kind, before_id=before_id, limit=limit
    )


@app.post("/api/conversations/{conv_id}/read")
def conversations_mark_read(
    conv_id: int,
    body: ReadUpToRequest,
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Mark messages up to up_to_id as read and notify online senders."""
    uid = ctx["user"]["id"]
    require_conv_member(conv_id, uid)
    newly = db.mark_messages_read(conv_id, uid, body.up_to_id)
    hub.notify_read_receipts(conv_id, uid, newly)
    return {"ok": True, "read_count": len(newly)}


@app.patch("/api/conversations/{conv_id}/me")
def conversations_update_prefs(
    conv_id: int,
    body: dict[str, Any],
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Update pinned, muted_until, archived preferences for the current user."""
    try:
        return db.update_conversation_member_prefs(conv_id, ctx["user"]["id"], body)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.patch("/api/conversations/{conv_id}/theme")
def conversations_update_theme(
    conv_id: int,
    body: ConversationThemeRequest,
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Update per-conversation theme_id / quick_emoji and broadcast to participants."""
    uid = ctx["user"]["id"]
    if body.theme_id is None and body.quick_emoji is None:
        raise HTTPException(status_code=400, detail="Provide theme_id or quick_emoji")
    try:
        res = db.update_conversation_theme(
            conv_id,
            uid,
            theme_id=body.theme_id,
            quick_emoji=body.quick_emoji,
        )
    except ValueError as exc:
        msg = str(exc)
        status = 404 if "not found" in msg.lower() else 400
        raise HTTPException(status_code=status, detail=msg) from exc

    hub.broadcast_to_conv(
        conv_id,
        {
            "type": "conversation_updated",
            "conversation_id": conv_id,
            "theme_id": res["theme_id"],
            "quick_emoji": res["quick_emoji"],
            "updated_by": uid,
        },
    )
    return res


@app.get("/api/messages/{msg_id}/info")
def message_delivery_info(
    msg_id: int,
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Return sent, delivered, and read timestamps for a message (sender only)."""
    info = db.get_message_delivery_info(msg_id, ctx["user"]["id"])
    if info is None:
        raise HTTPException(status_code=404, detail="Message not found")
    return info


@app.get("/v1/conversations")
def v1_conversations_list(
    cursor: str | None = Query(default=None),
    limit: int = Query(default=30, ge=1, le=100),
    folder: str | None = Query(default=None),
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Cursor-paginated conversations list for Messenger sync (folder: all/inbox/archived/requests)."""
    try:
        return db.list_user_conversations_paged(
            ctx["user"]["id"],
            online_user_ids=hub.online_user_ids(),
            cursor=cursor,
            limit=limit,
            folder=folder,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/v1/conversations")
def v1_conversations_create(
    body: V1ConversationCreateRequest,
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Create/find a direct conversation (with Message Requests routing) or create a group."""
    uid = ctx["user"]["id"]
    ctype = (body.type or "direct").strip().lower()
    if ctype in {"direct", "dm"}:
        if body.user_id is None:
            raise HTTPException(status_code=400, detail="user_id is required for direct conversations")
        try:
            return db.create_or_get_direct_conversation(uid, int(body.user_id))
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            status = 404 if "not found" in str(exc).lower() else 400
            raise HTTPException(status_code=status, detail=str(exc)) from exc

    if ctype == "group":
        title = (body.title if body.title is not None else body.name) or ""
        try:
            res = db.create_group_conversation(
                uid,
                title,
                body.description,
                body.member_ids,
                avatar_color=body.avatar_color,
                avatar_url=body.avatar_url,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        gid = res["group"]["id"]
        hub.broadcast_to_conv(
            gid,
            {"type": "conversation_updated", "conversation_id": gid},
            {"type": "conversation:updated", "conversation_id": gid},
        )
        return res

    raise HTTPException(status_code=400, detail="type must be 'direct' or 'group'")


@app.get("/v1/conversations/{conv_id}")
def v1_conversation_get(
    conv_id: int,
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Get conversation or group details for a member."""
    uid = ctx["user"]["id"]
    conv = db.get_conversation_for_user(conv_id, uid)
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    if conv["type"] == "group":
        grp = db.get_group_details(conv_id, uid, online_user_ids=hub.online_user_ids())
        if grp is None:
            raise HTTPException(status_code=404, detail="Group not found")
        return grp
    items = db._hydrate_conversation_rows(uid, [conv], online_user_ids=hub.online_user_ids())
    if not items:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return items[0]


@app.patch("/v1/conversations/{conv_id}")
def v1_conversation_patch(
    conv_id: int,
    body: dict[str, Any],
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Update group title/name, avatar_url, description, avatar_color, or admin toggles."""
    uid = ctx["user"]["id"]
    if not db.is_conversation_member(conv_id, uid):
        raise HTTPException(status_code=404, detail="Conversation not found")
    try:
        grp, sys_text = db.update_group_info(conv_id, uid, body)
    except ValueError as exc:
        msg = str(exc)
        status = 403 if "only group admins" in msg.lower() else (404 if "not found" in msg.lower() else 400)
        raise HTTPException(status_code=status, detail=msg) from exc

    hub.broadcast_to_conv(
        conv_id,
        {"type": "conversation_updated", "conversation_id": conv_id, "sys_text": sys_text},
        {"type": "conversation:updated", "conversation_id": conv_id, "sys_text": sys_text, "group": grp},
    )
    return grp


@app.post("/v1/conversations/{conv_id}/members")
def v1_conversation_add_members(
    conv_id: int,
    body: GroupMembersRequest,
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Add members to a group conversation."""
    uid = ctx["user"]["id"]
    if not db.is_conversation_member(conv_id, uid):
        raise HTTPException(status_code=404, detail="Group not found")
    try:
        added, skipped, sys_texts = db.add_group_members(conv_id, uid, body.user_ids)
    except ValueError as exc:
        msg = str(exc)
        status = 403 if "only group admins" in msg.lower() else 400
        raise HTTPException(status_code=status, detail=msg) from exc
    hub.broadcast_to_conv(
        conv_id,
        {"type": "member_added", "conversation_id": conv_id, "user_ids": added},
        {"type": "conversation:member_updated", "conversation_id": conv_id, "added": added, "sys_texts": sys_texts},
    )
    return {"added": added, "skipped": skipped, "sys_texts": sys_texts}


@app.delete("/v1/conversations/{conv_id}/members/{target_user_id}")
def v1_conversation_remove_member(
    conv_id: int,
    target_user_id: int,
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Kick a member (admin only) or leave group (self), with last-admin auto-handoff."""
    uid = ctx["user"]["id"]
    if not db.is_conversation_member(conv_id, uid):
        raise HTTPException(status_code=404, detail="Group not found")
    try:
        sys_text, promoted_id = db.remove_group_member(conv_id, uid, target_user_id)
    except ValueError as exc:
        msg = str(exc)
        status = 403 if "only group admins" in msg.lower() else (404 if "not a member" in msg.lower() else 400)
        raise HTTPException(status_code=status, detail=msg) from exc
    v1_ev = {"type": "member_removed", "conversation_id": conv_id, "user_id": target_user_id, "promoted_id": promoted_id}
    v2_ev = {"type": "conversation:member_updated", "conversation_id": conv_id, "removed_user_id": target_user_id, "promoted_id": promoted_id, "sys_text": sys_text}
    hub.broadcast_to_conv(conv_id, v1_ev, v2_ev)
    hub.send_to_user_protocol(target_user_id, v1_ev, v2_ev)
    return {"ok": True, "promoted_id": promoted_id, "sys_text": sys_text}


@app.patch("/v1/conversations/{conv_id}/members/{target_user_id}")
def v1_conversation_patch_member(
    conv_id: int,
    target_user_id: int,
    body: MemberPatchRequest,
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Promote/demote role (admin-only) and/or set participant nickname (1:1 or group)."""
    uid = ctx["user"]["id"]
    if not db.is_conversation_member(conv_id, uid):
        raise HTTPException(status_code=404, detail="Conversation not found")
    if body.role is None and body.nickname is None:
        raise HTTPException(status_code=400, detail="Provide role or nickname")

    out: dict[str, Any] = {"ok": True, "conversation_id": conv_id, "user_id": target_user_id}
    if body.role is not None:
        try:
            role_sys = db.set_group_member_role(conv_id, uid, target_user_id, body.role)
            out["role"] = body.role
            out["role_sys_text"] = role_sys
        except ValueError as exc:
            msg = str(exc)
            status = 403 if "only group admins" in msg.lower() else (404 if "not a member" in msg.lower() else 400)
            raise HTTPException(status_code=status, detail=msg) from exc

    if body.nickname is not None:
        try:
            nick_res = db.set_conversation_member_nickname(conv_id, uid, target_user_id, body.nickname)
            out["nickname"] = nick_res["nickname"]
            out["nick_sys_text"] = nick_res["sys_text"]
            sys_v1 = hub._format_msg_new(nick_res["sys_msg"])
            hub.broadcast_to_conv(conv_id, sys_v1, hub._as_v2_msg_new(sys_v1))
        except ValueError as exc:
            msg = str(exc)
            status = 404 if "not found" in msg.lower() else 400
            raise HTTPException(status_code=status, detail=msg) from exc

    hub.broadcast_to_conv(
        conv_id,
        {"type": "conversation_updated", "conversation_id": conv_id},
        {"type": "conversation:member_updated", "conversation_id": conv_id, "user_id": target_user_id, **{k: v for k, v in out.items() if k in {"role", "nickname"}}},
    )
    return out


@app.patch("/v1/conversations/{conv_id}/preferences")
def v1_conversation_preferences(
    conv_id: int,
    body: dict[str, Any],
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Update is_pinned, muted_until ('15m','1h','8h','24h','always',null), is_archived, is_unread_marked."""
    uid = ctx["user"]["id"]
    try:
        res = db.update_conversation_preferences(conv_id, uid, body)
    except ValueError as exc:
        msg = str(exc)
        status = 404 if "not found" in msg.lower() else 400
        raise HTTPException(status_code=status, detail=msg) from exc
    ev = {
        "type": "conversation:preferences_updated",
        "conversation_id": conv_id,
        "is_pinned": bool(res.get("pinned")),
        "pinned": bool(res.get("pinned")),
        "is_archived": bool(res.get("archived")),
        "archived": bool(res.get("archived")),
        "muted_until": res.get("muted_until"),
        "is_unread_marked": bool(res.get("is_unread_marked")),
    }
    hub.send_to_user_protocol(uid, ev, ev)
    return res


@app.delete("/v1/conversations/{conv_id}")
def v1_conversation_delete_thread(
    conv_id: int,
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, bool]:
    """Delete conversation history for current user only without affecting other participants."""
    uid = ctx["user"]["id"]
    try:
        db.delete_conversation_thread_for_user(conv_id, uid)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"ok": True}


@app.post("/v1/conversations/{conv_id}/accept")
def v1_conversation_accept_request(
    conv_id: int,
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Accept a pending Message Request, moving it into the main Chats inbox."""
    uid = ctx["user"]["id"]
    try:
        conv = db.accept_message_request(conv_id, uid)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    hub.send_to_user_protocol(
        uid,
        {"type": "conversation_updated", "conversation_id": conv_id},
        {"type": "conversation:updated", "conversation_id": conv_id},
    )
    return conv


@app.get("/v1/relationships")
def v1_relationships_list(
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Return friends, pending requests, blocked, and restricted users."""
    return db.get_relationships(ctx["user"]["id"], online_user_ids=hub.online_user_ids())


@app.post("/v1/relationships")
def v1_relationships_set(
    body: RelationshipRequest,
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Send/accept friend requests, block/unblock, or silently restrict/unrestrict a user."""
    uid = ctx["user"]["id"]
    act = body.action or body.status or ""
    try:
        res = db.set_relationship(uid, body.target_user_id, act)
    except ValueError as exc:
        msg = str(exc)
        status = 404 if "not found" in msg.lower() else 400
        raise HTTPException(status_code=status, detail=msg) from exc

    act_low = act.strip().lower()
    if act_low in {"block", "blocked", "unblock"}:
        hub.send_to_user(uid, {"type": "block_updated", "user_id": body.target_user_id, "blocked": act_low in {"block", "blocked"}})
        hub.refresh_presence_for_user(uid)
    elif act_low in {"restrict", "restricted", "unrestrict"}:
        # Never notify restricted user; only silently update presence state
        hub.refresh_presence_for_user(uid)
    else:
        hub.send_to_user_protocol(
            uid,
            {"type": "contact_updated", "user_id": body.target_user_id},
            {"type": "relationship:updated", "user_id": body.target_user_id, "status": res["status"]},
        )
        hub.send_to_user_protocol(
            body.target_user_id,
            {"type": "contact_updated", "user_id": uid},
            {"type": "relationship:updated", "user_id": uid, "status": res["status"]},
        )
    return res


@app.delete("/v1/relationships/{target_user_id}")
def v1_relationships_delete(
    target_user_id: int,
    kind: str = Query(default="all"),
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, bool]:
    """Remove friendship, pending request, block, or restriction."""
    uid = ctx["user"]["id"]
    res = db.remove_relationship(uid, target_user_id, kind=kind)
    hub.refresh_presence_for_user(uid)
    if kind in {"all", "friend", "pending"}:
        hub.send_to_user_protocol(
            uid,
            {"type": "contact_updated", "user_id": target_user_id},
            {"type": "relationship:updated", "user_id": target_user_id, "status": "none"},
        )
        hub.send_to_user_protocol(
            target_user_id,
            {"type": "contact_updated", "user_id": uid},
            {"type": "relationship:updated", "user_id": uid, "status": "none"},
        )
    return res


@app.post("/v1/reports")
def v1_reports_create(
    body: UserReportRequest,
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Submit a user, conversation, or message safety report."""
    uid = ctx["user"]["id"]
    try:
        rep = db.create_user_report(
            uid,
            body.reason,
            target_user_id=body.target_user_id,
            conversation_id=body.conversation_id,
            message_id=body.message_id,
            details=body.details,
        )
    except ValueError as exc:
        msg = str(exc)
        status = 429 if "rate limit" in msg.lower() else (404 if "not found" in msg.lower() else 400)
        raise HTTPException(status_code=status, detail=msg) from exc
    hub.emit_admin_event("report_created", report=rep)
    return rep


@app.get("/v1/conversations/{conv_id}/messages")
def v1_conversations_messages(
    conv_id: int,
    before_id: int | None = Query(default=None),
    limit: int = Query(default=40, ge=1, le=100),
    ctx: dict[str, Any] = Depends(require_user),
) -> list[dict[str, Any]]:
    """Cursor-paged messages (newest first) for a conversation."""
    if not db.is_conversation_member(conv_id, ctx["user"]["id"]):
        raise HTTPException(status_code=404, detail="Conversation not found")
    return db.get_conversation_messages(conv_id, ctx["user"]["id"], before_id=before_id, limit=limit)


@app.post("/v1/conversations/{conv_id}/read")
def v1_conversations_mark_read(
    conv_id: int,
    body: dict[str, Any],
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Mark messages up to last_read_message_id / up_to_id as read."""
    uid = ctx["user"]["id"]
    if not db.is_conversation_member(conv_id, uid):
        raise HTTPException(status_code=404, detail="Conversation not found")
    up_to = body.get("up_to_id", body.get("last_read_message_id"))
    if not isinstance(up_to, int) or up_to < 1:
        raise HTTPException(status_code=400, detail="Valid last_read_message_id or up_to_id required")
    newly = db.mark_messages_read(conv_id, uid, up_to)
    hub.notify_read_receipts(conv_id, uid, newly)
    return {"ok": True, "read_count": len(newly), "last_read_message_id": up_to}


@app.patch("/v1/messages/{msg_id}")
def v1_message_edit(
    msg_id: int,
    body: MessageEditRequest,
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Edit a text or E2EE message within edit_window_minutes (15m default) and broadcast."""
    uid = ctx["user"]["id"]
    require_message_access(msg_id, uid, require_sender=True)

    settings = db.get_runtime_settings()
    if body.envelope is not None:
        env = hub._validate_e2ee_envelope(body.envelope)
        if env is None:
            raise HTTPException(status_code=400, detail="Invalid E2EE envelope.")
        try:
            res = db.edit_conv_message(
                msg_id,
                uid,
                None,
                int(settings["edit_window_minutes"]),
                new_envelope=env,
                new_key_id=env["sender_key_id"],
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        v1_ev = {
            "type": "msg_edited",
            "id": res["id"],
            "conversation_id": res["conversation_id"],
            "e2ee": True,
            "envelope": res["envelope"],
            "text": None,
            "edited_at": res["edited_at"],
        }
        v2_ev = {**v1_ev, "type": "message:edited", "message_id": res["id"], "content": None}
        hub.broadcast_to_conv(res["conversation_id"], v1_ev, v2_ev)
        return {**res, "content": None}

    raw_txt = body.content if body.content is not None else body.text
    text = str(raw_txt or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="Edited message cannot be empty.")
    max_len = int(settings["max_message_length"])
    if len(text) > max_len:
        raise HTTPException(status_code=400, detail=f"Message too long (max {max_len} chars).")

    try:
        res = db.edit_conv_message(msg_id, uid, text, int(settings["edit_window_minutes"]))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    v1_ev = {
        "type": "msg_edited",
        "id": res["id"],
        "conversation_id": res["conversation_id"],
        "text": res["text"],
        "edited_at": res["edited_at"],
    }
    v2_ev = {**v1_ev, "type": "message:edited", "message_id": res["id"], "content": res["text"]}
    hub.broadcast_to_conv(res["conversation_id"], v1_ev, v2_ev)
    return {**res, "content": res["text"]}


@app.delete("/v1/messages/{msg_id}")
def v1_message_delete(
    msg_id: int,
    scope: str = Query(default="me"),
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Unsend for everyone (scope='all') or remove for self (scope='me')."""
    if scope not in {"me", "all"}:
        raise HTTPException(status_code=400, detail="scope must be 'me' or 'all'")
    user = ctx["user"]
    uid = int(user["id"])
    orig = require_message_access(msg_id, uid)

    if scope == "me":
        conv_id = db.hide_message_for_user(msg_id, uid)
        hub.send_to_user_protocol(
            uid,
            {"type": "msg_deleted", "id": msg_id, "conversation_id": conv_id, "scope": "me"},
            {"type": "message:deleted", "id": msg_id, "message_id": msg_id, "conversation_id": conv_id, "scope": "me"},
        )
        return {"ok": True, "id": msg_id, "conversation_id": conv_id, "scope": "me"}

    is_admin_or_mod = user.get("role") in {"admin", "moderator"}
    if not is_admin_or_mod and int(orig["sender_id"]) != uid:
        raise HTTPException(status_code=403, detail="You can only unsend your own messages for everyone.")

    settings = db.get_runtime_settings()
    try:
        conv_id = db.delete_message_for_everyone(
            msg_id,
            uid,
            user["username"],
            is_admin_or_mod,
            int(settings["delete_for_everyone_window_minutes"]),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    del_ts = int(time.time())
    v1_ev = {"type": "msg_deleted", "id": msg_id, "conversation_id": conv_id, "scope": "all"}
    v2_ev = {
        "type": "message:unsent",
        "id": msg_id,
        "message_id": msg_id,
        "conversation_id": conv_id,
        "scope": "all",
        "deleted_for_all_at": del_ts,
        "deleted_by": user["username"],
    }
    hub.broadcast_to_conv(conv_id, v1_ev, v2_ev)
    return {"ok": True, "id": msg_id, "conversation_id": conv_id, "scope": "all", "deleted_for_all_at": del_ts}


@app.post("/v1/messages/{msg_id}/reactions")
def v1_message_react(
    msg_id: int,
    body: MessageReactRequest,
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Toggle/replace reaction emoji on a message and broadcast updates."""
    uid = ctx["user"]["id"]
    try:
        conv_id, counts = db.toggle_message_reaction(msg_id, uid, body.emoji)
    except ValueError as exc:
        msg = str(exc)
        status = 404 if "not found" in msg.lower() else 400
        raise HTTPException(status_code=status, detail=msg) from exc

    for m_uid in db.get_conversation_member_ids(conv_id):
        rdata = db.get_message_reactions(msg_id, viewer_id=m_uid)
        v1_ev = {
            "type": "reaction_update",
            "id": msg_id,
            "conversation_id": conv_id,
            "counts": counts,
            "mine": rdata["mine"],
            "details": rdata["details"],
        }
        v2_ev = {**v1_ev, "type": "reaction:update", "message_id": msg_id}
        hub.send_to_user_protocol(m_uid, v1_ev, v2_ev)

    return db.get_message_reactions(msg_id, viewer_id=uid)


@app.get("/v1/conversations/{conv_id}/pins")
def v1_conversations_pins(
    conv_id: int,
    ctx: dict[str, Any] = Depends(require_user),
) -> list[dict[str, Any]]:
    """List pinned messages in a conversation."""
    uid = ctx["user"]["id"]
    if not db.is_conversation_member(conv_id, uid):
        raise HTTPException(status_code=404, detail="Conversation not found")
    return db.get_pinned_messages(conv_id, uid)


@app.post("/v1/conversations/{conv_id}/pins/{msg_id}")
def v1_conversations_pin_message(
    conv_id: int,
    msg_id: int,
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Pin a message in a conversation and broadcast."""
    uid = ctx["user"]["id"]
    try:
        res = db.pin_conv_message(conv_id, msg_id, uid, pinned=True)
    except ValueError as exc:
        msg = str(exc)
        status = 404 if "not found" in msg.lower() else 400
        raise HTTPException(status_code=status, detail=msg) from exc
    ev = {"type": "message:pinned", **res}
    hub.broadcast_to_conv(conv_id, ev, ev)
    return res


@app.delete("/v1/conversations/{conv_id}/pins/{msg_id}")
def v1_conversations_unpin_message(
    conv_id: int,
    msg_id: int,
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Unpin a message in a conversation and broadcast."""
    uid = ctx["user"]["id"]
    try:
        res = db.pin_conv_message(conv_id, msg_id, uid, pinned=False)
    except ValueError as exc:
        msg = str(exc)
        status = 404 if "not found" in msg.lower() else 400
        raise HTTPException(status_code=status, detail=msg) from exc
    ev = {"type": "message:pinned", **res}
    hub.broadcast_to_conv(conv_id, ev, ev)
    return res


@app.post("/v1/messages/{msg_id}/forward")
def v1_message_forward(
    msg_id: int,
    body: MessageForwardRequest,
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Forward a readable message to one or more target conversations and deliver over WS."""
    uid = ctx["user"]["id"]
    try:
        saved_rows = db.forward_conv_message(
            msg_id,
            body.target_conversation_ids,
            uid,
            client_msg_ids=body.client_msg_ids,
            envelopes=body.envelopes,
            plaintext=body.plaintext,
        )
    except ValueError as exc:
        msg = str(exc)
        status = 404 if "not found" in msg.lower() else 400
        raise HTTPException(status_code=status, detail=msg) from exc

    delivered_items: list[dict[str, Any]] = []
    for saved in saved_rows:
        t_cid = int(saved["conversation_id"])
        member_ids = db.get_conversation_member_ids(t_cid)
        v1_p = hub._format_msg_new(saved)
        v2_p = hub._as_v2_msg_new(v1_p)
        conv_row = db._run_query("SELECT type FROM conversations WHERE id = ?", (t_cid,), fetch="one")
        conv_type = conv_row["type"] if conv_row else "group"
        for m_uid in member_ids:
            if m_uid != uid and conv_type == "dm" and db.is_blocked(m_uid, uid):
                continue
            out_v1 = v1_p
            out_v2 = v2_p
            if m_uid != uid and db.is_blocked(m_uid, uid):
                out_v1 = {**v1_p, "blocked_sender": True}
                out_v2 = {**v2_p, "blocked_sender": True}
            delivered = hub.send_to_user_protocol(m_uid, out_v1, out_v2)
            if m_uid != uid and delivered:
                db.mark_message_delivered(int(saved["id"]), m_uid)
        delivered_items.append(v1_p)
    return {"ok": True, "items": delivered_items}


# --- Step 5: Link Previews (SSRF-safe), Shared Albums, Polls, GIF Search ---


_FALLBACK_GIFS: list[dict[str, Any]] = [
    {"id": "fb-party", "title": "Party Celebration", "tags": ["party", "yay", "celebrate", "congrats", "happy"], "bg": "linear-gradient(135deg,#f59e0b,#ec4899)", "emoji": "🎉", "label": "WOOHOO!"},
    {"id": "fb-heart", "title": "Sending Love", "tags": ["love", "heart", "hug", "cute", "miss"], "bg": "linear-gradient(135deg,#f43f5e,#fb7185)", "emoji": "💖", "label": "LOVE IT"},
    {"id": "fb-lol", "title": "Laughing Out Loud", "tags": ["lol", "laugh", "funny", "haha", "rofl"], "bg": "linear-gradient(135deg,#eab308,#f97316)", "emoji": "🤣", "label": "LOL!"},
    {"id": "fb-mindblown", "title": "Mind Blown", "tags": ["wow", "mind", "shock", "omg", "epic"], "bg": "linear-gradient(135deg,#6366f1,#a855f7)", "emoji": "🤯", "label": "WHOA"},
    {"id": "fb-thumbs", "title": "Awesome Thumbs Up", "tags": ["ok", "yes", "nice", "good", "thumbs", "agree"], "bg": "linear-gradient(135deg,#0084ff,#22d3ee)", "emoji": "👍", "label": "NICE!"},
    {"id": "fb-coffee", "title": "Coding Coffee", "tags": ["code", "dev", "coffee", "work", "morning"], "bg": "linear-gradient(135deg,#0f172a,#334155)", "emoji": "☕", "label": "SHIP IT"},
    {"id": "fb-clap", "title": "Bravo Applause", "tags": ["clap", "bravo", "win", "gg", "team"], "bg": "linear-gradient(135deg,#10b981,#14b8a6)", "emoji": "👏", "label": "BRAVO!"},
    {"id": "fb-fire", "title": "On Fire", "tags": ["fire", "lit", "hot", "amazing", "cool"], "bg": "linear-gradient(135deg,#ef4444,#f97316)", "emoji": "🔥", "label": "LIT!"},
]


def _make_svg_gif_data_url(emoji: str, label: str, colors: tuple[str, str]) -> str:
    """Build a crisp animated SVG data URI for curated fallback GIF cards (no external network needed)."""
    import urllib.parse as _up
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 240 160">'
        f'<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">'
        f'<stop offset="0%" stop-color="{colors[0]}"/><stop offset="100%" stop-color="{colors[1]}"/>'
        f'</linearGradient></defs>'
        f'<rect width="240" height="160" rx="16" fill="url(#g)"/>'
        f'<text x="120" y="86" font-size="60" text-anchor="middle">'
        f'{emoji}'
        f'<animateTransform attributeName="transform" type="scale" additive="sum" '
        f'values="1;1.12;1" dur="1.4s" repeatCount="indefinite" />'
        f'</text>'
        f'<text x="120" y="132" font-family="system-ui,sans-serif" font-weight="800" '
        f'font-size="20" fill="#ffffff" text-anchor="middle" letter-spacing="2">{label}</text>'
        f'</svg>'
    )
    return "data:image/svg+xml;charset=utf-8," + _up.quote(svg)


_FALLBACK_COLORS: dict[str, tuple[str, str]] = {
    "fb-party": ("#f59e0b", "#ec4899"),
    "fb-heart": ("#f43f5e", "#fb7185"),
    "fb-lol": ("#eab308", "#f97316"),
    "fb-mindblown": ("#6366f1", "#a855f7"),
    "fb-thumbs": ("#0084ff", "#22d3ee"),
    "fb-coffee": ("#0f172a", "#334155"),
    "fb-clap": ("#10b981", "#14b8a6"),
    "fb-fire": ("#ef4444", "#f97316"),
}


@app.post("/v1/links/preview")
def v1_links_preview(
    body: LinkPreviewRequest,
    _ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Fetch sanitized OpenGraph metadata for an http/https URL (strict SSRF protection)."""
    raw_url = (body.url or "").strip()
    try:
        linkpreview.validate_public_url(raw_url)
    except linkpreview.UnsafeUrlError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    cached = db.get_cached_link_preview(raw_url)
    if cached is not None:
        return cached

    try:
        preview = linkpreview.fetch_link_preview(raw_url)
    except linkpreview.UnsafeUrlError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Could not fetch link preview: {exc}") from exc

    try:
        db.save_link_preview(raw_url, preview)
    except Exception:
        pass
    return preview


@app.get("/v1/conversations/{conv_id}/albums")
def v1_albums_list(
    conv_id: int,
    ctx: dict[str, Any] = Depends(require_user),
) -> list[dict[str, Any]]:
    """List shared media albums for a conversation."""
    try:
        return db.list_conversation_albums(conv_id, ctx["user"]["id"])
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/v1/conversations/{conv_id}/albums")
def v1_albums_create_or_add(
    conv_id: int,
    body: AlbumCreateRequest,
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Create a shared album or assign media attachment IDs into it."""
    try:
        return db.create_or_add_album_items(conv_id, ctx["user"]["id"], body.album_name, body.attachment_ids)
    except ValueError as exc:
        msg = str(exc)
        raise HTTPException(status_code=404 if "not found" in msg.lower() else 400, detail=msg) from exc


@app.delete("/v1/conversations/{conv_id}/albums/{album_name}/items/{attachment_id}")
def v1_albums_remove_item(
    conv_id: int,
    album_name: str,
    attachment_id: str,
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, bool]:
    """Remove an attachment from a shared album."""
    try:
        removed = db.remove_album_item(conv_id, ctx["user"]["id"], album_name, attachment_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"ok": True, "removed": removed}


@app.get("/v1/gifs/search", dependencies=[Depends(require_flag("gifs"))])
def v1_gifs_search(
    q: str = Query(default="", max_length=80),
    limit: int = Query(default=16, ge=1, le=30),
    _ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Search GIFs via GIPHY or Tenor when configured, or return curated fallback pack."""
    import httpx as _httpx

    query = q.strip()
    giphy_key = (_config.GIPHY_API_KEY or "").strip()
    tenor_key = (_config.TENOR_API_KEY or "").strip()

    if giphy_key:
        try:
            endpoint = "https://api.giphy.com/v1/gifs/search" if query else "https://api.giphy.com/v1/gifs/trending"
            params: dict[str, Any] = {"api_key": giphy_key, "limit": limit, "rating": "pg-13"}
            if query:
                params["q"] = query
            r = _httpx.get(endpoint, params=params, timeout=5.0)
            if r.status_code == 200:
                items = []
                for g in (r.json().get("data") or []):
                    imgs = g.get("images") or {}
                    full_u = ((imgs.get("fixed_height") or imgs.get("original") or {}).get("url") or "").strip()
                    prev_u = ((imgs.get("fixed_height_small") or imgs.get("fixed_height") or {}).get("url") or full_u).strip()
                    if full_u.startswith("https://"):
                        items.append({
                            "id": str(g.get("id") or ""),
                            "title": str(g.get("title") or "GIF")[:100],
                            "url": full_u,
                            "preview_url": prev_u if prev_u.startswith("https://") else full_u,
                            "provider": "giphy",
                        })
                return {"items": items, "source": "giphy", "note": ""}
        except Exception:
            pass

    if tenor_key:
        try:
            endpoint = "https://tenor.googleapis.com/v2/search" if query else "https://tenor.googleapis.com/v2/featured"
            params = {"key": tenor_key, "limit": limit, "media_filter": "gif,tinygif"}
            if query:
                params["q"] = query
            r = _httpx.get(endpoint, params=params, timeout=5.0)
            if r.status_code == 200:
                items = []
                for g in (r.json().get("results") or []):
                    mf = g.get("media_formats") or {}
                    full_u = ((mf.get("gif") or {}).get("url") or "").strip()
                    prev_u = ((mf.get("tinygif") or mf.get("gif") or {}).get("url") or full_u).strip()
                    if full_u.startswith("https://"):
                        items.append({
                            "id": str(g.get("id") or ""),
                            "title": str(g.get("content_description") or "GIF")[:100],
                            "url": full_u,
                            "preview_url": prev_u if prev_u.startswith("https://") else full_u,
                            "provider": "tenor",
                        })
                return {"items": items, "source": "tenor", "note": ""}
        except Exception:
            pass

    ql = query.lower()
    matched = [
        it for it in _FALLBACK_GIFS
        if not ql or ql in it["title"].lower() or ql in it["label"].lower() or any(ql in t for t in it["tags"])
    ]
    out_items = [
        {
            "id": it["id"],
            "title": it["title"],
            "url": f"/api/gifs/builtin/{it['id']}.svg",
            "preview_url": f"/api/gifs/builtin/{it['id']}.svg",
            "data_url": _make_svg_gif_data_url(it["emoji"], it["label"], _FALLBACK_COLORS[it["id"]]),
            "emoji": it["emoji"],
            "label": it["label"],
            "bg": it["bg"],
            "provider": "builtin",
        }
        for it in matched[:limit]
    ]
    return {
        "items": out_items,
        "source": "fallback",
        "note": "Showing built-in animated GIF pack (configure GIPHY_API_KEY or TENOR_API_KEY for live web search).",
    }


@app.post("/v1/conversations/{conv_id}/polls")
def v1_polls_create(
    conv_id: int,
    body: PollCreateRequest,
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Create a poll message inside a conversation and broadcast over WS."""
    uid = ctx["user"]["id"]
    try:
        poll_state, saved_msg = db.create_poll(
            conv_id,
            uid,
            body.question,
            body.options,
            allow_multiple=body.allow_multiple,
        )
    except ValueError as exc:
        msg = str(exc)
        raise HTTPException(status_code=404 if "not found" in msg.lower() else 400, detail=msg) from exc

    v1_p = hub._format_msg_new(saved_msg)
    v1_p["poll"] = poll_state
    v2_p = hub._as_v2_msg_new(v1_p)
    for m_uid in db.get_conversation_member_ids(conv_id):
        delivered = hub.send_to_user_protocol(m_uid, v1_p, v2_p)
        if m_uid != uid and delivered:
            db.mark_message_delivered(int(saved_msg["id"]), m_uid)
    return {"ok": True, "poll": poll_state, "message": v1_p}


@app.get("/api/gifs/builtin/{gif_id}.svg")
def serve_builtin_gif_svg(gif_id: str) -> Response:
    """Serve curated animated SVG GIF fallback assets cleanly."""
    clean_id = gif_id.removesuffix(".svg")
    match = next((it for it in _FALLBACK_GIFS if it["id"] == clean_id), None)
    if match is None:
        raise HTTPException(status_code=404, detail="GIF not found")
    c0, c1 = _FALLBACK_COLORS[clean_id]
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 240 160">'
        f'<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">'
        f'<stop offset="0%" stop-color="{c0}"/><stop offset="100%" stop-color="{c1}"/>'
        f'</linearGradient></defs>'
        f'<rect width="240" height="160" rx="16" fill="url(#g)"/>'
        f'<text x="120" y="86" font-size="60" text-anchor="middle">{match["emoji"]}'
        f'<animateTransform attributeName="transform" type="scale" additive="sum" '
        f'values="1;1.12;1" dur="1.4s" repeatCount="indefinite" /></text>'
        f'<text x="120" y="132" font-family="system-ui,sans-serif" font-weight="800" '
        f'font-size="20" fill="#ffffff" text-anchor="middle" letter-spacing="2">{match["label"]}</text>'
        f'</svg>'
    )
    return Response(content=svg, media_type="image/svg+xml", headers={"X-Content-Type-Options": "nosniff"})


@app.post("/v1/polls/{poll_id}/vote")
def v1_polls_vote(
    poll_id: int,
    body: PollVoteRequest,
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Vote or update vote on a poll and broadcast poll:updated over WS."""
    uid = ctx["user"]["id"]
    try:
        updated = db.vote_poll(poll_id, uid, body.option_ids)
    except ValueError as exc:
        msg = str(exc)
        raise HTTPException(status_code=404 if "not found" in msg.lower() else 400, detail=msg) from exc

    conv_id = updated["conversation_id"]
    for m_uid in db.get_conversation_member_ids(conv_id):
        my_opts = [
            int(opt["id"])
            for opt in updated["options"]
            if any(int(v["user_id"]) == m_uid for v in opt.get("voters", []))
        ]
        ev = {
            "type": "poll:updated",
            "conversation_id": conv_id,
            "poll": {**updated, "my_option_ids": my_opts},
        }
        hub.send_to_user_protocol(m_uid, ev, ev)
    return {"ok": True, "poll": updated}


# --- Step 6: WebRTC ICE Config & Call History Endpoints ---


@app.get("/v1/rtc/config", dependencies=[Depends(require_flag("calls"))])
def v1_rtc_config(
    _ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Return configured STUN/TURN ICE servers for authenticated WebRTC clients."""
    return {"iceServers": _config.get_ice_servers()}


@app.get("/v1/calls", dependencies=[Depends(require_flag("calls"))])
def v1_calls_list(
    limit: int = Query(default=40, ge=1, le=100),
    ctx: dict[str, Any] = Depends(require_user),
) -> list[dict[str, Any]]:
    """Return the authenticated user's recent call history."""
    return db.list_user_calls(ctx["user"]["id"], limit=limit)


# --- Step 7: 24h Stories, 60-Char Notes, Vanish Mode & Disappearing Messages ---


def _fmt_disp_label(sec: int | None) -> str:
    if not sec:
        return "off"
    if sec == 300:
        return "5m"
    if sec == 3600:
        return "1h"
    if sec == 86400:
        return "24h"
    if sec == 604800:
        return "7d"
    return f"{sec}s"


@app.post("/v1/stories", dependencies=[Depends(require_flag("stories"))])
def v1_stories_create(
    body: StoryCreateRequest,
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    uid = ctx["user"]["id"]
    try:
        story = db.create_story(
            uid,
            media_type=body.media_type,
            media_url=body.media_url,
            caption=body.caption,
            bg_style=body.bg_style,
            music_label=body.music_label,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    ev = {"type": "story:new", "author_id": uid, "story": story}
    for peer_id in db._get_visible_peer_ids(uid):
        hub.send_to_user_protocol(peer_id, ev, ev)
    return story


@app.get("/v1/stories", dependencies=[Depends(require_flag("stories"))])
def v1_stories_list(
    ctx: dict[str, Any] = Depends(require_user),
) -> list[dict[str, Any]]:
    return db.list_active_stories(ctx["user"]["id"])


@app.post("/v1/stories/{story_id}/view", dependencies=[Depends(require_flag("stories"))])
def v1_stories_view(
    story_id: int,
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    try:
        return db.record_story_view(story_id, ctx["user"]["id"])
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/v1/stories/{story_id}/viewers", dependencies=[Depends(require_flag("stories"))])
def v1_stories_viewers(
    story_id: int,
    ctx: dict[str, Any] = Depends(require_user),
) -> list[dict[str, Any]]:
    try:
        return db.get_story_viewers(story_id, ctx["user"]["id"])
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/v1/stories/{story_id}/reply", dependencies=[Depends(require_flag("stories"))])
def v1_stories_reply(
    story_id: int,
    body: StoryReplyRequest,
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    uid = ctx["user"]["id"]
    st = db.get_story_by_id(story_id)
    if st is None:
        raise HTTPException(status_code=404, detail="Story not found.")
    author_id = int(st["author_id"])
    if author_id == uid:
        raise HTTPException(status_code=400, detail="Cannot reply to your own story.")
    if db._is_blocked_between(uid, author_id):
        raise HTTPException(status_code=403, detail="Cannot reply to this user.")
    txt = str(body.text or "").strip()[:500]
    if not txt:
        raise HTTPException(status_code=400, detail="Reply text cannot be empty.")

    dm = db.get_or_create_dm(uid, author_id)
    conv_id = int(dm["id"])
    meta = {
        "story_reply": {
            "story_id": story_id,
            "preview_text": str(st.get("caption") or "")[:100],
            "media_url": st.get("media_url"),
            "media_type": st.get("media_type") or "text",
        }
    }
    saved, _ = db.save_conv_message(
        conv_id,
        uid,
        f"srep-{story_id}-{uid}-{int(time.time() * 1000)}",
        txt,
        kind="text",
        metadata=meta,
    )
    v1_p = hub._format_msg_new(saved)
    v2_p = hub._as_v2_msg_new(v1_p)
    for m_uid in db.get_conversation_member_ids(conv_id):
        delivered = hub.send_to_user_protocol(m_uid, v1_p, v2_p)
        if m_uid != uid and delivered:
            db.mark_message_delivered(int(saved["id"]), m_uid)
    return {"ok": True, "conversation_id": conv_id, "message": v1_p}


@app.delete("/v1/stories/{story_id}", dependencies=[Depends(require_flag("stories"))])
def v1_stories_delete(
    story_id: int,
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, bool]:
    try:
        db.delete_story(story_id, ctx["user"]["id"])
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"ok": True}


@app.post("/v1/notes")
def v1_notes_upsert(
    body: NoteUpsertRequest,
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    uid = ctx["user"]["id"]
    try:
        note = db.upsert_user_note(uid, body.content)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    ev = {"type": "note:updated", "user_id": uid, "note": {**note, "is_self": False}}
    for peer_id in db._get_visible_peer_ids(uid):
        if not db.is_restricted(uid, peer_id):
            hub.send_to_user_protocol(peer_id, ev, ev)
    return note


@app.get("/v1/notes")
def v1_notes_list(
    ctx: dict[str, Any] = Depends(require_user),
) -> list[dict[str, Any]]:
    return db.list_active_notes(ctx["user"]["id"])


@app.delete("/v1/notes")
def v1_notes_delete(
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, bool]:
    uid = ctx["user"]["id"]
    db.delete_user_note(uid)
    ev = {"type": "note:updated", "user_id": uid, "note": None}
    for peer_id in db._get_visible_peer_ids(uid):
        hub.send_to_user_protocol(peer_id, ev, ev)
    return {"ok": True}


@app.patch("/v1/conversations/{conv_id}/ephemeral")
def v1_conversation_ephemeral_patch(
    conv_id: int,
    body: EphemeralPatchRequest,
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    uid = ctx["user"]["id"]
    before = db.get_conversation_for_user(conv_id, uid)
    if before is None:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    raw_fields = body.model_fields_set
    disp_arg: Any = ...
    if body.clear_disappearing or "disappearing_sec" in raw_fields:
        disp_arg = None if body.clear_disappearing else body.disappearing_sec
    try:
        res = db.update_conversation_ephemeral(
            conv_id,
            uid,
            vanish_mode=body.vanish_mode,
            disappearing_sec=disp_arg,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    # If Vanish Mode was turned OFF, purge seen vanish messages immediately
    cleared_ids: list[int] = []
    if before.get("vanish_mode") and not res["vanish_mode"]:
        cleared_ids = db.clear_seen_vanish_messages(conv_id, uid, clear_all_vanish=False)

    actor_name = ctx["user"].get("display_name") or ctx["user"].get("username") or "Someone"
    sys_parts = []
    if "vanish_mode" in raw_fields and bool(before.get("vanish_mode")) != res["vanish_mode"]:
        sys_parts.append(f"{actor_name} turned {'on' if res['vanish_mode'] else 'off'} Vanish Mode")
    if ("disappearing_sec" in raw_fields or body.clear_disappearing) and before.get("disappearing_sec") != res["disappearing_sec"]:
        if res["disappearing_sec"]:
            sys_parts.append(f"{actor_name} set disappearing messages to {_fmt_disp_label(res['disappearing_sec'])}")
        else:
            sys_parts.append(f"{actor_name} turned off disappearing messages")

    member_ids = db.get_conversation_member_ids(conv_id)
    ev = {"type": "conversation:ephemeral_updated", **res}
    for m_uid in member_ids:
        hub.send_to_user_protocol(m_uid, ev, ev)
    if cleared_ids:
        cl_ev = {"type": "vanish:cleared", "conversation_id": conv_id, "message_ids": cleared_ids}
        for m_uid in member_ids:
            hub.send_to_user_protocol(m_uid, cl_ev, cl_ev)

    for txt in sys_parts:
        saved, is_dup = db.save_conv_message(
            conv_id,
            uid,
            f"eph-{conv_id}-{uid}-{time.time_ns()}",
            txt,
            kind="system",
        )
        if not is_dup:
            v1_p = hub._format_msg_new(saved)
            v2_p = hub._as_v2_msg_new(v1_p)
            for m_uid in member_ids:
                hub.send_to_user_protocol(m_uid, v1_p, v2_p)
    return {**res, "cleared_ids": cleared_ids}


@app.post("/v1/conversations/{conv_id}/vanish/clear")
def v1_conversation_vanish_clear(
    conv_id: int,
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    uid = ctx["user"]["id"]
    try:
        deleted_ids = db.clear_seen_vanish_messages(conv_id, uid, clear_all_vanish=False)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if deleted_ids:
        ev = {"type": "vanish:cleared", "conversation_id": conv_id, "message_ids": deleted_ids}
        for m_uid in db.get_conversation_member_ids(conv_id):
            hub.send_to_user_protocol(m_uid, ev, ev)
    return {"ok": True, "message_ids": deleted_ids}


@app.post("/v1/conversations/{conv_id}/screenshot-alert")
def v1_conversation_screenshot_alert(
    conv_id: int,
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    uid = ctx["user"]["id"]
    if not db.is_conversation_member(conv_id, uid):
        raise HTTPException(status_code=404, detail="Conversation not found.")
    msg = hub.emit_screenshot_alert(conv_id, uid)
    return {"ok": True, "alerted": msg is not None, "message": msg}


# --- Step 8: E2EE Secret Backup, App Lock, Multi-Device Registry & Unified Search ---

_app_lock_failures: dict[int, list[float]] = {}
_app_lock_locks: dict[int, float] = {}
_app_lock_guard = threading.Lock()


@app.put("/v1/e2ee/backup", dependencies=[Depends(require_flag("e2ee_backup"))])
def v1_e2ee_backup_put(
    body: E2eeBackupPutRequest,
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Store opaque zero-knowledge E2EE key backup encrypted client-side."""
    try:
        return db.upsert_user_key_backup(
            ctx["user"]["id"],
            backup_version=body.backup_version,
            kdf_salt_b64=body.kdf_salt_b64,
            kdf_iterations=body.kdf_iterations,
            iv_b64=body.iv_b64,
            ciphertext_b64=body.ciphertext_b64,
            key_fingerprint=body.key_fingerprint,
            backup_type=body.backup_type,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/v1/e2ee/backup", dependencies=[Depends(require_flag("e2ee_backup"))])
def v1_e2ee_backup_get(
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    bk = db.get_user_key_backup_v2(ctx["user"]["id"])
    if bk is None:
        raise HTTPException(status_code=404, detail="No encrypted backup found.")
    return bk


@app.delete("/v1/e2ee/backup", dependencies=[Depends(require_flag("e2ee_backup"))])
def v1_e2ee_backup_delete(
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, bool]:
    deleted = db.delete_user_key_backup_v2(ctx["user"]["id"])
    return {"ok": True, "deleted": deleted}


@app.get("/v1/security/app-lock")
def v1_app_lock_status(
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    return db.get_app_lock_status(ctx["user"]["id"])


@app.post("/v1/security/app-lock")
def v1_app_lock_set(
    body: AppLockConfigRequest,
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    try:
        return db.set_app_lock(
            ctx["user"]["id"],
            enabled=body.enabled,
            pin=body.pin,
            current_pin=body.current_pin,
            timeout_sec=body.timeout_sec,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/v1/security/app-lock/verify")
def v1_app_lock_verify(
    body: AppLockVerifyRequest,
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, bool]:
    uid = ctx["user"]["id"]
    now = time.monotonic()
    with _app_lock_guard:
        lock_until = _app_lock_locks.get(uid, 0.0)
        if lock_until > now:
            raise HTTPException(status_code=429, detail="Too many failed PIN attempts. Try again shortly.")
    if db.verify_app_lock_pin(uid, body.pin):
        with _app_lock_guard:
            _app_lock_failures.pop(uid, None)
            _app_lock_locks.pop(uid, None)
        return {"ok": True}
    with _app_lock_guard:
        fails = [t for t in _app_lock_failures.get(uid, []) if now - t < 300.0]
        fails.append(now)
        _app_lock_failures[uid] = fails
        if len(fails) >= 5:
            _app_lock_locks[uid] = now + 60.0
            raise HTTPException(status_code=429, detail="Too many failed PIN attempts. Locked for 60s.")
    raise HTTPException(status_code=403, detail="Incorrect PIN.")


@app.post("/v1/devices/register")
def v1_devices_register(
    body: DeviceRegisterRequest,
    request: Request,
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    ua_fallback = (request.headers.get("user-agent") or "Web Browser")[:80]
    name = (body.device_name or "").strip() or ua_fallback
    return db.register_user_device(
        ctx["user"]["id"],
        platform=body.platform,
        device_name=name,
        push_token=body.push_token,
        identity_pub_key=body.identity_pub_key,
        existing_device_id=body.device_id,
    )


@app.get("/v1/devices")
def v1_devices_list(
    current_device_id: int | None = Query(default=None),
    ctx: dict[str, Any] = Depends(require_user),
) -> list[dict[str, Any]]:
    return db.list_user_devices(ctx["user"]["id"], current_device_id=current_device_id)


@app.delete("/v1/devices/{device_id}")
def v1_devices_revoke(
    device_id: int,
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    uid = ctx["user"]["id"]
    revoked = db.revoke_user_device(uid, device_id)
    if not revoked:
        raise HTTPException(status_code=404, detail="Device not found.")
    disconnected = hub.disconnect_device(uid, device_id)
    return {"ok": True, "device_id": device_id, "disconnected_sockets": disconnected}


@app.get("/v1/search")
def v1_unified_search(
    q: str = Query(default="", max_length=120),
    scope: str = Query(default="all"),
    conversation_id: int | None = Query(default=None),
    limit: int = Query(default=30, ge=1, le=60),
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    return db.unified_search(
        ctx["user"]["id"],
        q,
        scope=scope,
        conversation_id=conversation_id,
        limit=limit,
    )


class KeyUploadRequest(BaseModel):
    public_key: str
    device_id: str = "primary"
    backup_blob: str | None = None
    backup_salt: str | None = None
    backup_iterations: int | None = None


@app.put("/api/keys")
def upload_user_key(
    body: KeyUploadRequest,
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Upload or replace the authenticated user's ECDH public key and optional encrypted backup."""
    uid = int(ctx["user"]["id"])
    try:
        rec, key_changed = db.upsert_user_key(
            uid,
            body.public_key,
            device_id=body.device_id,
            backup_blob=body.backup_blob,
            backup_salt=body.backup_salt,
            backup_iterations=body.backup_iterations,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if key_changed:
        hub.notify_key_changed(uid, ctx["user"]["display_name"], rec["key_id"])
    return {**rec, "key_changed": key_changed}


@app.get("/api/keys/me/backup")
def get_my_key_backup(
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Return the authenticated user's own encrypted key backup (never visible to others)."""
    backup = db.get_user_key_backup(int(ctx["user"]["id"]))
    if backup is None:
        raise HTTPException(status_code=404, detail="No key found")
    return backup


@app.delete("/api/keys/me/backup")
def delete_my_key_backup(
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Delete the authenticated user's encrypted key backup from the server."""
    db.delete_user_key_backup(int(ctx["user"]["id"]))
    return {"deleted": True}


@app.get("/api/keys/{target_user_id}")
def get_peer_public_key(
    target_user_id: int,
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Return a user's active public key if allowed to message them and not blocked."""
    uid = int(ctx["user"]["id"])
    if target_user_id != uid:
        target = db.get_user_by_id(target_user_id)
        if target is None or not target.get("is_active"):
            raise HTTPException(status_code=404, detail="User not found")
        if db._is_blocked_between(uid, target_user_id):
            raise HTTPException(status_code=404, detail="Key not available")
        t_settings = db.get_user_settings(target_user_id)
        if t_settings["who_can_message"] == "contacts":
            if not db._is_in_contacts(target_user_id, uid):
                # Allow if they already share an existing DM
                dm_key = f"{min(uid, target_user_id)}:{max(uid, target_user_id)}"
                existing_dm = db._run_query(
                    "SELECT id FROM conversations WHERE dm_key = ?", (dm_key,), fetch="one"
                )
                if existing_dm is None:
                    raise HTTPException(status_code=403, detail="User only accepts messages from contacts")
    key = db.get_active_user_key(target_user_id)
    if key is None:
        raise HTTPException(status_code=404, detail="No public key found")
    return key


class GroupCreateRequest(BaseModel):
    name: str
    description: str = ""
    member_ids: list[int] = []
    avatar_color: int = 0


@app.post("/api/groups")
def groups_create(
    body: GroupCreateRequest,
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Create a new group conversation."""
    uid = ctx["user"]["id"]
    try:
        res = db.create_group_conversation(
            uid,
            body.name,
            body.description,
            body.member_ids,
            avatar_color=body.avatar_color,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    gid = res["group"]["id"]
    hub.broadcast_to_conv(gid, {"type": "conversation_updated", "conversation_id": gid})
    return res


@app.get("/api/groups/{group_id}")
def groups_get(
    group_id: int,
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Return group metadata and members (404 if not a member)."""
    grp = db.get_group_details(group_id, ctx["user"]["id"], online_user_ids=hub.online_user_ids())
    if grp is None:
        raise HTTPException(status_code=404, detail="Group not found")
    return grp


@app.patch("/api/groups/{group_id}")
def groups_patch(
    group_id: int,
    body: dict[str, Any],
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Update group name, description, avatar_color, or admin toggles."""
    uid = ctx["user"]["id"]
    if not db.is_conversation_member(group_id, uid):
        raise HTTPException(status_code=404, detail="Group not found")
    try:
        grp, _ = db.update_group_info(group_id, uid, body)
    except ValueError as exc:
        raise HTTPException(status_code=403 if "Only group admins" in str(exc) else 400, detail=str(exc)) from exc
    hub.broadcast_to_conv(group_id, {"type": "conversation_updated", "conversation_id": group_id})
    return grp


@app.post("/api/groups/{group_id}/members")
def groups_add_members(
    group_id: int,
    body: GroupMembersRequest,
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Add members to a group (group admins only)."""
    uid = ctx["user"]["id"]
    if not db.is_conversation_member(group_id, uid):
        raise HTTPException(status_code=404, detail="Group not found")
    try:
        added, skipped, _ = db.add_group_members(group_id, uid, body.user_ids)
    except ValueError as exc:
        raise HTTPException(status_code=403 if "Only group admins" in str(exc) else 400, detail=str(exc)) from exc
    hub.broadcast_to_conv(group_id, {"type": "member_added", "conversation_id": group_id, "user_ids": added})
    return {"added": added, "skipped": skipped}


@app.delete("/api/groups/{group_id}/members/{target_user_id}")
def groups_remove_member(
    group_id: int,
    target_user_id: int,
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Remove a member (admin) or leave group (self)."""
    uid = ctx["user"]["id"]
    if not db.is_conversation_member(group_id, uid):
        raise HTTPException(status_code=404, detail="Group not found")
    try:
        _, promoted_id = db.remove_group_member(group_id, uid, target_user_id)
    except ValueError as exc:
        raise HTTPException(status_code=403 if "Only group admins" in str(exc) else 400, detail=str(exc)) from exc
    ev = {"type": "member_removed", "conversation_id": group_id, "user_id": target_user_id, "promoted_id": promoted_id}
    hub.broadcast_to_conv(group_id, ev)
    hub.send_to_user(target_user_id, ev)
    return {"ok": True, "promoted_id": promoted_id}


@app.post("/api/groups/{group_id}/promote")
def groups_promote(
    group_id: int,
    body: UserIdRequest,
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, bool]:
    """Promote a member to group admin."""
    uid = ctx["user"]["id"]
    if not db.is_conversation_member(group_id, uid):
        raise HTTPException(status_code=404, detail="Group not found")
    try:
        db.set_group_member_role(group_id, uid, body.user_id, "admin")
    except ValueError as exc:
        raise HTTPException(status_code=403 if "Only group admins" in str(exc) else 400, detail=str(exc)) from exc
    hub.broadcast_to_conv(group_id, {"type": "conversation_updated", "conversation_id": group_id})
    return {"ok": True}


@app.post("/api/groups/{group_id}/demote")
def groups_demote(
    group_id: int,
    body: UserIdRequest,
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, bool]:
    """Demote a group admin to member."""
    uid = ctx["user"]["id"]
    if not db.is_conversation_member(group_id, uid):
        raise HTTPException(status_code=404, detail="Group not found")
    try:
        db.set_group_member_role(group_id, uid, body.user_id, "member")
    except ValueError as exc:
        raise HTTPException(status_code=403 if "Only group admins" in str(exc) else 400, detail=str(exc)) from exc
    hub.broadcast_to_conv(group_id, {"type": "conversation_updated", "conversation_id": group_id})
    return {"ok": True}


@app.post("/api/groups/{group_id}/invite/regenerate")
def groups_regen_invite(
    group_id: int,
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, str]:
    """Regenerate group invite code (group admins only)."""
    uid = ctx["user"]["id"]
    if not db.is_conversation_member(group_id, uid):
        raise HTTPException(status_code=404, detail="Group not found")
    try:
        code = db.regenerate_group_invite(group_id, uid)
    except ValueError as exc:
        raise HTTPException(status_code=403 if "Only group admins" in str(exc) else 400, detail=str(exc)) from exc
    return {"invite_code": code}


@app.get("/api/group-invites/{code}")
def group_invites_preview(
    code: str,
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Preview group name and member count from an invite code (rate limited 30/min)."""
    uid = ctx["user"]["id"]
    now = time.monotonic()
    with _user_auth_lock:
        hits = [t for t in _user_search_hits.get(uid, []) if now - t < 60]
        if len(hits) >= 30:
            raise HTTPException(status_code=429, detail="Invite lookup rate limit exceeded")
        hits.append(now)
        _user_search_hits[uid] = hits
    prev = db.get_group_by_invite(code)
    if prev is None:
        raise HTTPException(status_code=404, detail="Group invite link is invalid")
    return prev


@app.post("/api/group-invites/{code}/join")
def group_invites_join(
    code: str,
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Join a group using an invite code."""
    uid = ctx["user"]["id"]
    try:
        grp, newly = db.join_group_by_invite(code, uid)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if newly:
        hub.broadcast_to_conv(grp["id"], {"type": "member_added", "conversation_id": grp["id"], "user_ids": [uid]})
    return grp



@app.get("/api/nettools/interfaces")
def nettools_interfaces(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    """Return server network interfaces (admin only)."""
    if not ENABLE_NETWORK_TOOLS:
        raise HTTPException(status_code=404, detail="Network tools disabled")
    _require_admin_header(authorization)
    return nettools.get_interfaces()


@app.get("/api/nettools/ports")
def nettools_ports(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    """Return listening ports on the server (admin only)."""
    if not ENABLE_NETWORK_TOOLS:
        raise HTTPException(status_code=404, detail="Network tools disabled")
    _require_admin_header(authorization)
    return nettools.get_listening_ports()


@app.get("/api/lab/handshake")
def lab_handshake(
    runs: int = Query(default=5, ge=1, le=20),
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """Measure real TCP 3-way handshake times against this server's own TCP port."""
    _require_admin_header(authorization)
    results: list[dict[str, Any]] = []
    for idx in range(1, runs + 1):
        t0 = time.perf_counter()
        sock = socket.create_connection(("127.0.0.1", TCP_PORT), timeout=2.0)
        t1 = time.perf_counter()
        local_port = sock.getsockname()[1]
        peer = sock.getpeername()
        remote_addr = f"{peer[0]}:{peer[1]}"
        t2 = time.perf_counter()
        sock.close()
        t3 = time.perf_counter()
        results.append(
            {
                "run": idx,
                "local_port": local_port,
                "remote_addr": remote_addr,
                "connect_ms": round((t1 - t0) * 1000.0, 3),
                "close_ms": round((t3 - t2) * 1000.0, 3),
            }
        )

    times = [r["connect_ms"] for r in results]
    return {
        "runs": results,
        "min_ms": min(times),
        "avg_ms": round(sum(times) / len(times), 3),
        "max_ms": max(times),
    }


@app.get("/api/lab/ws-upgrades")
def lab_ws_upgrades(authorization: str | None = Header(default=None)) -> list[dict[str, Any]]:
    """Return recent /ws HTTP->WebSocket upgrade headers (admin only)."""
    _require_admin_header(authorization)
    with _ws_upgrades_lock:
        return list(reversed(_ws_upgrades))


@app.get("/api/lab/frame-info")
def lab_frame_info(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    """Return active server interface, default gateway, and NetChat ports (admin only)."""
    if not ENABLE_NETWORK_TOOLS:
        raise HTTPException(status_code=404, detail="Network tools disabled")
    _require_admin_header(authorization)
    return nettools.get_frame_info()


@app.get("/api/lab/arp-lookup")
def lab_arp_lookup(
    ip: str = Query(...),
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """Look up the MAC address for a local IP in the OS ARP cache (admin only)."""
    if not ENABLE_NETWORK_TOOLS:
        raise HTTPException(status_code=404, detail="Network tools disabled")
    _require_admin_header(authorization)
    try:
        return nettools.arp_lookup(ip)
    except nettools.ToolError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/lab/backlog")
def start_backlog_lab(
    body: BacklogLabRequest,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """Start an isolated listen(backlog) lab experiment (admin only)."""
    if not ENABLE_LAB:
        raise HTTPException(status_code=404, detail="Lab disabled")
    _require_admin_header(authorization)
    try:
        backlog_lab.start_experiment(body.backlog, body.clients, body.mode)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except backlog_lab.LabBusyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"started": True}


@app.websocket("/ws/lab")
async def ws_backlog_lab(websocket: WebSocket) -> None:
    """Stream live backlog lab events to an authenticated admin."""
    if not ENABLE_LAB or not _is_ws_origin_allowed(websocket):
        await websocket.close(code=1008)
        return
    token = websocket.query_params.get("token")
    if not _verify_admin_token(token):
        await websocket.close(code=1008)
        return

    await websocket.accept()
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    def on_lab_event(ev: dict[str, Any]) -> None:
        try:
            loop.call_soon_threadsafe(queue.put_nowait, ev)
        except RuntimeError:
            pass

    backlog_lab.subscribe(on_lab_event)
    disconnect_task = asyncio.create_task(websocket.receive())
    try:
        while True:
            queue_task = asyncio.create_task(queue.get())
            done, _ = await asyncio.wait(
                {queue_task, disconnect_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if disconnect_task in done:
                queue_task.cancel()
                break
            await websocket.send_json(queue_task.result())
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        disconnect_task.cancel()
        backlog_lab.unsubscribe(on_lab_event)


@app.websocket("/ws/nettools")
async def ws_nettools(websocket: WebSocket) -> None:
    """Stream whitelisted network tool output lines to an authenticated admin."""
    if not ENABLE_NETWORK_TOOLS or not _is_ws_origin_allowed(websocket):
        await websocket.close(code=1008)
        return

    token = websocket.query_params.get("token")
    if not _verify_admin_token(token):
        await websocket.close(code=1008)
        return

    await websocket.accept()
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()

    async def _writer() -> None:
        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                await websocket.send_json(item)
        except (WebSocketDisconnect, RuntimeError):
            pass

    writer_task = asyncio.create_task(_writer())
    try:
        while True:
            req = await websocket.receive_json()
            if req.get("type") == "ping":
                await queue.put({"type": "pong", "id": req.get("id")})
                continue
            tool = str(req.get("tool", ""))
            host = req.get("host")

            def on_line(line: str) -> None:
                try:
                    loop.call_soon_threadsafe(
                        queue.put_nowait, {"line": line, "done": False}
                    )
                except RuntimeError:
                    pass

            def on_done(code: int) -> None:
                try:
                    loop.call_soon_threadsafe(
                        queue.put_nowait, {"done": True, "exit": code}
                    )
                except RuntimeError:
                    pass

            try:
                nettools.run_streaming(tool, host, token, on_line, on_done)
            except nettools.ToolError as exc:
                await queue.put({"line": f"Error: {exc}", "done": True, "exit": 1})
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        try:
            queue.put_nowait(None)
        except RuntimeError:
            pass
        try:
            await writer_task
        except Exception:
            writer_task.cancel()


@app.get("/api/layer-info")
def layer_info(request: Request) -> dict[str, Any]:
    """Return TCP/IP 4-layer display metadata for the browser Layer Map."""
    return {
        "server_ip": request.url.hostname or HOST,
        "web_port": request.url.port or WEB_PORT,
        "tcp_port": TCP_PORT,
        "client_ip": request.client.host if request.client else "127.0.0.1",
        "client_port": request.client.port if request.client else 0,
        "protocol_ws": "WebSocket frames over HTTP",
        "protocol_tcp": "Custom JSON chat protocol on TCP",
        "ttl_note": "IPv4 packet with TTL (hop limit)",
        "link_note": "MAC addresses are not visible to the app; see arp -a and Wireshark",
    }


@app.get("/api/limits")
def get_public_limits() -> dict[str, Any]:
    """Return runtime upload and message limits for client-side pre-validation."""
    settings = db.get_runtime_settings()
    return {
        "max_file_size_mb": int(settings.get("max_file_size_mb", _config.MAX_FILE_SIZE_MB)),
        "max_upload_mb": int(_config.MAX_UPLOAD_MB),
        "max_message_length": int(settings.get("max_message_length", 500)),
        "chunk_size": 8192,
    }


@app.post("/api/files/{file_id}/url")
def create_file_signed_url(
    file_id: str,
    ctx: dict[str, Any] = Depends(require_user),
) -> dict[str, Any]:
    """Issue a short-lived (60s) signed URL so <img>/<video>/<audio> can fetch protected files."""
    uid = int(ctx["user"]["id"])
    require_file_access(file_id, uid)
    token, exp = create_signed_file_token(file_id, uid)
    return {"url": f"/api/files/{file_id}?t={token}", "expires_at": exp}


def _parse_range_header(range_header: str, file_size: int) -> tuple[int, int] | None:
    """Parse a single HTTP byte range 'bytes=start-end'. Returns None if invalid."""
    if not range_header or not range_header.lower().startswith("bytes="):
        return None
    spec = range_header[6:].strip().split(",")[0].strip()
    if "-" not in spec:
        return None
    start_s, end_s = spec.split("-", 1)
    try:
        if start_s == "":
            # Suffix range: bytes=-N
            suffix = int(end_s)
            if suffix <= 0:
                return None
            start = max(0, file_size - suffix)
            end = file_size - 1
        else:
            start = int(start_s)
            end = int(end_s) if end_s else file_size - 1
    except ValueError:
        return None
    if start < 0 or end < start or start >= file_size:
        return None
    end = min(end, file_size - 1)
    return start, end


@app.get("/api/files/{file_id}")
def download_protected_file(
    file_id: str,
    request: Request,
    t: str | None = Query(default=None),
    download: int = Query(default=0),
    authorization: str | None = Header(default=None),
) -> Response:
    """Serve a conversation attachment with auth, membership check, safe MIME, and HTTP Range."""
    uid: int | None = None
    bearer = _extract_bearer(authorization)
    if bearer:
        res = db.get_session_by_token(bearer)
        if res is not None:
            _sess, user = res
            uid = int(user["id"])
    elif t:
        uid = verify_signed_file_token(file_id, t)

    if uid is None:
        raise HTTPException(status_code=401, detail="Authentication required")

    row = require_file_access(file_id, uid)

    target = file_manager.resolve_file_target(file_id)
    if target is None:
        raise HTTPException(status_code=404, detail="File not found")

    kind_loc, location, safe_name = target
    mime = str(row.get("mime") or "application/octet-stream")
    is_inline = (mime in INLINE_SAFE_MIMES) and not bool(download)

    if kind_loc == "cloud":
        signed_url = create_cloud_signed_url(
            str(location),
            download_name=None if is_inline else safe_name,
        )
        if not signed_url:
            raise HTTPException(status_code=502, detail="Could not generate download URL")
        if is_inline:
            media_kind = "video" if mime.startswith("video/") else "image"
            signed_url = apply_cloudinary_transforms(signed_url, kind=media_kind)
        return RedirectResponse(
            url=signed_url,
            status_code=307,
            headers={
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "private, max-age=300",
            },
        )

    assert isinstance(location, Path)
    path = location
    disposition = "inline" if is_inline else "attachment"
    safe_hdr_name = safe_name.replace('"', "_")
    file_size = path.stat().st_size

    base_headers = {
        "X-Content-Type-Options": "nosniff",
        "Accept-Ranges": "bytes",
        "Content-Disposition": f'{disposition}; filename="{safe_hdr_name}"',
        "Cache-Control": "private, max-age=60",
    }

    range_header = request.headers.get("range")
    if range_header and file_size > 0:
        parsed = _parse_range_header(range_header, file_size)
        if parsed is None:
            return Response(
                status_code=416,
                headers={"Content-Range": f"bytes */{file_size}", "X-Content-Type-Options": "nosniff"},
            )
        start, end = parsed
        length = end - start + 1
        with open(path, "rb") as fh:
            fh.seek(start)
            data = fh.read(length)
        headers = {
            **base_headers,
            "Content-Range": f"bytes {start}-{end}/{file_size}",
            "Content-Length": str(len(data)),
        }
        return Response(content=data, status_code=206, media_type=mime, headers=headers)

    return FileResponse(
        path=str(path),
        media_type=mime,
        headers=base_headers,
    )


@app.get("/files/{file_id}")
def download_file(
    file_id: str,
    t: str | None = Query(default=None),
    authorization: str | None = Header(default=None),
) -> Response:
    """Serve an uploaded file as an attachment (auth + strict app-layer RLS enforced)."""
    uid: int | None = None
    bearer = _extract_bearer(authorization)
    if bearer:
        res = db.get_session_by_token(bearer)
        if res is not None:
            _sess, user = res
            uid = int(user["id"])
    elif t:
        uid = verify_signed_file_token(file_id, t)
    if uid is None:
        raise HTTPException(status_code=401, detail="Authentication required")

    require_file_access(file_id, uid)
    target = file_manager.resolve_file_target(file_id)
    if target is None:
        raise HTTPException(status_code=404, detail="File not found")
    kind_loc, location, safe_name = target
    if kind_loc == "cloud":
        signed_url = create_cloud_signed_url(str(location), download_name=safe_name)
        if not signed_url:
            raise HTTPException(status_code=502, detail="Could not generate download URL")
        return RedirectResponse(
            url=signed_url,
            status_code=307,
            headers={"X-Content-Type-Options": "nosniff"},
        )
    assert isinstance(location, Path)
    return FileResponse(
        path=str(location),
        filename=safe_name,
        media_type="application/octet-stream",
    )


@app.post("/api/admin/login")
def admin_login(body: AdminLoginRequest, request: Request):
    """Verify admin/moderator password with IP lockout and issue 8-hour token."""
    ip = request.client.host if request.client else "unknown"
    now = time.time()

    with _login_lock:
        lock_until = _login_locks.get(ip)
        if lock_until is not None:
            if lock_until > now:
                retry_after = max(1, int(lock_until - now))
                return JSONResponse(
                    status_code=429,
                    content={"detail": "Too many failed login attempts.", "retry_after": retry_after},
                )
            del _login_locks[ip]

    pw_bytes = body.password.encode("utf-8")
    role: str | None = None
    if hmac.compare_digest(pw_bytes, ADMIN_PASSWORD.encode("utf-8")):
        role = "admin"
    elif MOD_PASSWORD and hmac.compare_digest(pw_bytes, MOD_PASSWORD.encode("utf-8")):
        role = "moderator"

    if role is None:
        time.sleep(0.25)
        with _login_lock:
            fails = [t for t in _login_failures.get(ip, []) if (now - t) < _LOGIN_WINDOW]
            fails.append(now)
            _login_failures[ip] = fails
            if len(fails) >= _LOGIN_MAX_FAILS:
                _login_locks[ip] = now + _LOGIN_LOCK_SECONDS
                _login_failures[ip] = []
                db.add_audit("anonymous", "unknown", "login_locked", target=ip, ip=ip)
                return JSONResponse(
                    status_code=429,
                    content={"detail": "Too many failed login attempts.", "retry_after": int(_LOGIN_LOCK_SECONDS)},
                )
        db.add_audit("anonymous", "unknown", "login_failed", target=ip, ip=ip)
        raise HTTPException(status_code=401, detail="Invalid credentials")

    with _login_lock:
        _login_failures.pop(ip, None)

    token = secrets.token_urlsafe(32)
    expires_at = now + _TOKEN_TTL_SECONDS
    with _tokens_lock:
        _admin_tokens[token] = {"role": role, "expires_at": expires_at}

    db.add_audit(role, role, "login", target=ip, ip=ip)
    return {
        "token": token,
        "role": role,
        "expires_at": int(expires_at),
        "expires_in": _TOKEN_TTL_SECONDS,
    }


@app.post("/api/admin/logout")
def admin_logout(actor: dict[str, Any] = Depends(require_role("admin", "moderator"))) -> dict[str, bool]:
    """Invalidate the current admin/moderator token."""
    with _tokens_lock:
        _admin_tokens.pop(actor["token"], None)
    db.add_audit(actor["role"], actor["role"], "logout", ip=actor["ip"])
    return {"ok": True}


@app.get("/api/admin/me")
def admin_me(actor: dict[str, Any] = Depends(require_role("admin", "moderator"))) -> dict[str, Any]:
    """Return current session role and token expiry timestamp."""
    return {"role": actor["role"], "expires_at": int(actor["expires_at"])}


@app.get("/api/admin/audit")
def admin_list_audit(
    actor_filter: str = Query(default="", alias="actor"),
    action: str = Query(default=""),
    date_from: int | None = Query(default=None),
    date_to: int | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=100),
    actor: dict[str, Any] = Depends(require_role("admin")),
) -> dict[str, Any]:
    """Return paginated immutable audit log entries (admin only)."""
    return db.list_audit(
        actor=actor_filter,
        action=action,
        date_from=date_from,
        date_to=date_to,
        page=page,
        page_size=page_size,
    )


@app.get("/api/server-info")
def server_info(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    """Return TCP/Web server configuration and socket family metadata (admin only)."""
    _require_admin_header(authorization)
    return {
        "host": HOST,
        "tcp_port": TCP_PORT,
        "web_port": WEB_PORT,
        "backlog": BACKLOG,
        "address_family": "AF_INET (IPv4)",
        "socket_type": "SOCK_STREAM (TCP)",
    }


@app.get("/api/events")
def list_events(
    since: int = Query(default=0, ge=0),
    authorization: str | None = Header(default=None),
) -> list[dict[str, Any]]:
    """Return socket lifecycle events with id greater than `since` (admin only)."""
    _require_admin_header(authorization)
    return get_events(since_id=since)


@app.get("/api/stats")
def get_stats(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    """Return connection statistics snapshot (admin only)."""
    _require_admin_header(authorization)
    return netstats.snapshot()


@app.post("/api/admin/kick/{nickname}")
def admin_kick_user(
    nickname: str,
    actor: dict[str, Any] = Depends(require_role("admin", "moderator")),
) -> dict[str, Any]:
    """Kick an online user from the admin dashboard."""
    ok = hub.kick_by_nickname(nickname, actor=actor["role"])
    if not ok:
        raise HTTPException(status_code=404, detail=f"User '{nickname}' not found")
    db.add_audit(actor["role"], actor["role"], "kick", target=nickname, ip=actor["ip"])
    return {"kicked": nickname}


@app.get("/api/admin/users")
def admin_list_users(
    actor: dict[str, Any] = Depends(require_role("admin", "moderator")),
) -> list[dict[str, Any]]:
    """Return live users from hub + netstats + active mute status."""
    return hub.get_admin_users()


@app.post("/api/admin/users/{nickname}/kick")
def admin_kick_user_v2(
    nickname: str,
    body: ReasonRequest | None = None,
    actor: dict[str, Any] = Depends(require_role("admin", "moderator")),
) -> dict[str, Any]:
    """Kick an online user and close their active sessions."""
    nick = _validate_nick_param(nickname)
    reason = _validate_reason(body.reason if body else "")
    kicked = hub.kick_by_nickname(nick, actor=actor["role"], reason=reason)
    u = db.get_user_by_username(nick)
    if u is not None:
        db.delete_all_sessions(u["id"])
    elif not kicked:
        raise HTTPException(status_code=404, detail=f"User '{nick}' not found")
    db.add_audit(actor["role"], actor["role"], "kick", target=nick, detail=reason, ip=actor["ip"])
    return {"kicked": nick}


@app.post("/api/admin/users/{nickname}/mute")
def admin_mute_user(
    nickname: str,
    body: MuteRequest,
    actor: dict[str, Any] = Depends(require_role("admin", "moderator")),
) -> dict[str, Any]:
    """Mute a user for 1..525600 minutes."""
    nick = _validate_nick_param(nickname)
    mins = _validate_minutes(body.minutes) or 10
    reason = _validate_reason(body.reason)
    hub.mute_user(nick, mins, reason, actor=actor["role"], actor_role=actor["role"], ip=actor["ip"])
    return {"muted": nick, "minutes": mins}


@app.post("/api/admin/users/{nickname}/unmute")
def admin_unmute_user(
    nickname: str,
    actor: dict[str, Any] = Depends(require_role("admin", "moderator")),
) -> dict[str, Any]:
    """Remove a user's active mute."""
    nick = _validate_nick_param(nickname)
    hub.unmute_user(nick, actor=actor["role"], actor_role=actor["role"], ip=actor["ip"])
    return {"unmuted": nick}


@app.post("/api/admin/users/{nickname}/warn")
def admin_warn_user(
    nickname: str,
    body: TextRequest,
    actor: dict[str, Any] = Depends(require_role("admin", "moderator")),
) -> dict[str, Any]:
    """Send a highlighted warning toast to an online user."""
    nick = _validate_nick_param(nickname)
    text = _validate_reason(body.text)
    if not text:
        raise HTTPException(status_code=400, detail="Warning text cannot be empty")
    if not hub.warn_user(nick, text, actor=actor["role"], actor_role=actor["role"], ip=actor["ip"]):
        raise HTTPException(status_code=404, detail=f"User '{nick}' not found")
    return {"warned": nick}


@app.post("/api/admin/users/{nickname}/message")
def admin_message_user(
    nickname: str,
    body: TextRequest,
    actor: dict[str, Any] = Depends(require_role("admin", "moderator")),
) -> dict[str, Any]:
    """Send a private system message from Admin to an online user."""
    nick = _validate_nick_param(nickname)
    text = (body.text or "").strip()[:500]
    if not text:
        raise HTTPException(status_code=400, detail="Message text cannot be empty")
    if not hub.send_admin_message(nick, text, actor=actor["role"], actor_role=actor["role"], ip=actor["ip"]):
        raise HTTPException(status_code=404, detail=f"User '{nick}' not found")
    return {"sent": nick}


@app.post("/api/admin/ban")
def admin_ban_user(
    body: BanRequest,
    actor: dict[str, Any] = Depends(require_role("admin")),
) -> dict[str, Any]:
    """Ban a user permanently or for `minutes` (by username and user_id) and revoke sessions."""
    nick = _validate_nick_param(body.nickname)
    mins = _validate_minutes(body.minutes)
    reason = _validate_reason(body.reason)
    hub.ban_user(nick, reason=reason, minutes=mins, actor=actor["role"], actor_role=actor["role"], ip=actor["ip"])
    u = db.get_user_by_username(nick)
    if u is not None:
        exp = (int(time.time()) + mins * 60) if mins is not None else None
        db.add_ban(f"uid:{u['id']}", actor["role"], reason=reason, expires_at=exp, banned_by_role=actor["role"])
        db.delete_all_sessions(u["id"])
    return {"banned": nick, "minutes": mins}


@app.delete("/api/admin/ban/{nickname}")
def admin_unban_user(
    nickname: str,
    actor: dict[str, Any] = Depends(require_role("admin")),
) -> dict[str, Any]:
    """Remove a ban (admin only)."""
    nick = _validate_nick_param(nickname)
    removed = db.remove_ban(nick)
    u = db.get_user_by_username(nick)
    if u is not None:
        db.remove_ban(f"uid:{u['id']}")
    db.add_audit(actor["role"], actor["role"], "unban", target=nick, ip=actor["ip"])
    return {"unbanned": nick, "removed": removed}


@app.get("/api/admin/registered-users")
def admin_registered_users(
    q: str = Query(default=""),
    actor: dict[str, Any] = Depends(require_role("admin", "moderator")),
) -> list[dict[str, Any]]:
    """List registered user accounts for the Admin Panel."""
    return db.list_registered_users(q=q, online_user_ids=hub.online_user_ids())


@app.post("/api/admin/users/{user_id}/reset-sessions")
def admin_reset_user_sessions(
    user_id: int,
    actor: dict[str, Any] = Depends(require_role("admin")),
) -> dict[str, bool]:
    """Revoke all sessions and disconnect active sockets for user_id."""
    u = db.get_user_by_id(user_id)
    if u is None:
        raise HTTPException(status_code=404, detail="User not found")
    db.delete_all_sessions(user_id)
    hub.kick_by_nickname(u["username"], actor=actor["role"], reason="Sessions reset by admin")
    db.add_audit(actor["role"], actor["role"], "reset_sessions", target=u["username"], ip=actor["ip"])
    return {"ok": True}


@app.delete("/api/admin/users/{user_id}/account")
def admin_delete_account(
    user_id: int,
    actor: dict[str, Any] = Depends(require_role("admin")),
) -> dict[str, Any]:
    """Admin-initiated soft-delete & anonymization of a user account."""
    res = db.admin_delete_user_account(user_id)
    if res is None:
        raise HTTPException(status_code=404, detail="User not found")
    hub.kick_by_nickname(res["username"], actor=actor["role"], reason="Account deleted by admin")
    db.add_audit(actor["role"], actor["role"], "delete_account", target=res["username"], ip=actor["ip"])
    return {"deleted": user_id}


@app.get("/api/admin/bans")
def admin_list_bans(
    actor: dict[str, Any] = Depends(require_role("admin", "moderator")),
) -> list[dict[str, Any]]:
    """Return active bans."""
    return db.list_bans()


@app.get("/api/admin/mutes")
def admin_list_mutes(
    actor: dict[str, Any] = Depends(require_role("admin", "moderator")),
) -> list[dict[str, Any]]:
    """Return active mutes."""
    return db.list_mutes()


@app.get("/api/admin/rooms")
def admin_list_rooms(
    actor: dict[str, Any] = Depends(require_role("admin", "moderator")),
) -> list[dict[str, Any]]:
    """Return rooms with member count, message count, and rules."""
    return hub.get_admin_rooms()


@app.post("/api/admin/rooms")
def admin_create_room(
    body: RoomCreateRequest,
    actor: dict[str, Any] = Depends(require_role("admin")),
) -> dict[str, Any]:
    """Create a room with rules (admin only)."""
    name = _validate_nick_param(body.name)
    if db.get_room_meta(name) is not None:
        raise HTTPException(status_code=409, detail=f"Room '{name}' already exists")
    db.ensure_room_meta(name, created_by=actor["role"])
    meta = db.update_room_meta(
        name,
        topic=body.topic,
        locked=body.locked,
        read_only=body.read_only,
        max_users=body.max_users,
    )
    db.add_audit(actor["role"], actor["role"], "room_create", target=name, ip=actor["ip"])
    return meta or {}


@app.patch("/api/admin/rooms/{name}")
def admin_patch_room(
    name: str,
    body: RoomPatchRequest,
    actor: dict[str, Any] = Depends(require_role("admin")),
) -> dict[str, Any]:
    """Update room topic, locked, read_only, or max_users (admin only)."""
    if name == DEFAULT_ROOM and body.locked is True:
        raise HTTPException(status_code=400, detail="Default room 'general' cannot be locked")
    meta = db.update_room_meta(
        name,
        topic=body.topic,
        locked=body.locked,
        read_only=body.read_only,
        max_users=body.max_users,
    )
    if meta is None:
        raise HTTPException(status_code=404, detail=f"Room '{name}' not found")
    hub.broadcast_room_updated(name)
    db.add_audit(actor["role"], actor["role"], "room_update", target=name, detail=str(body.model_dump(exclude_none=True)), ip=actor["ip"])
    return meta


@app.delete("/api/admin/rooms/{name}")
def admin_delete_room(
    name: str,
    actor: dict[str, Any] = Depends(require_role("admin")),
) -> dict[str, Any]:
    """Delete a room and move its members to #general (admin only)."""
    if name == DEFAULT_ROOM:
        raise HTTPException(status_code=400, detail="Default room 'general' cannot be deleted")
    hub.evict_room_to_general(name)
    deleted = db.delete_room_meta(name)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Room '{name}' not found")
    db.add_audit(actor["role"], actor["role"], "room_delete", target=name, ip=actor["ip"])
    return {"deleted": name}


@app.post("/api/admin/rooms/{name}/clear")
def admin_clear_room(
    name: str,
    body: ConfirmRequest,
    actor: dict[str, Any] = Depends(require_role("admin")),
) -> dict[str, Any]:
    """Clear stored message history for a room after typed confirmation."""
    if body.confirm.strip() != name:
        raise HTTPException(status_code=400, detail="Confirmation text must match the room name")
    count = db.clear_room_messages(name)
    db.add_audit(actor["role"], actor["role"], "room_clear", target=name, detail=f"deleted={count}", ip=actor["ip"])
    return {"cleared": name, "count": count}


@app.get("/api/admin/messages")
def admin_list_messages(
    room: str = Query(default=""),
    sender: str = Query(default=""),
    q: str = Query(default=""),
    date_from: int | None = Query(default=None, alias="from"),
    date_to: int | None = Query(default=None, alias="to"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=100),
    actor: dict[str, Any] = Depends(require_role("admin", "moderator")),
) -> dict[str, Any]:
    """Search and paginate stored chat messages."""
    return db.list_messages(
        room=room,
        sender=sender,
        q=q,
        date_from=date_from,
        date_to=date_to,
        page=page,
        page_size=page_size,
    )


def _csv_safe(val: Any) -> str:
    """Prefix formula-triggering characters (=, +, -, @) with an apostrophe."""
    s = str(val if val is not None else "")
    if s and s[0] in ("=", "+", "-", "@"):
        return "'" + s
    return s


@app.get("/api/admin/messages/export.csv")
def admin_export_messages_csv(
    room: str = Query(default=""),
    sender: str = Query(default=""),
    q: str = Query(default=""),
    actor: dict[str, Any] = Depends(require_role("admin")),
) -> Response:
    """Export filtered messages as CSV with formula-injection protection (admin only)."""
    data = db.list_messages(room=room, sender=sender, q=q, page=1, page_size=100)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["id", "ts", "room", "sender", "text", "deleted", "deleted_by"])
    for m in data["items"]:
        writer.writerow([
            m["id"],
            m["ts"],
            _csv_safe(m["room"]),
            _csv_safe(m["sender"]),
            _csv_safe(m["text"]),
            m["deleted"],
            _csv_safe(m["deleted_by"]),
        ])
    db.add_audit(actor["role"], actor["role"], "messages_export_csv", target=room or "all", ip=actor["ip"])
    return Response(
        content=buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="netchat-messages.csv"'},
    )


@app.delete("/api/admin/messages/{msg_id}")
def admin_delete_message(
    msg_id: int,
    actor: dict[str, Any] = Depends(require_role("admin", "moderator")),
) -> dict[str, Any]:
    """Soft-delete a message and broadcast removal to the room."""
    row = db.soft_delete_message(msg_id, actor["role"])
    if row is None:
        raise HTTPException(status_code=404, detail="Message not found")
    hub.broadcast_message_deleted(row["room"], msg_id)
    db.add_audit(actor["role"], actor["role"], "message_delete", target=str(msg_id), detail=row["room"], ip=actor["ip"])
    return {"deleted": msg_id}


@app.get("/api/admin/reports")
def admin_list_reports(
    status: str = Query(default=""),
    actor: dict[str, Any] = Depends(require_role("admin", "moderator")),
) -> list[dict[str, Any]]:
    """List user message reports, optionally filtered by status."""
    return db.list_reports(status=status)


@app.post("/api/admin/reports/{report_id}/resolve")
def admin_resolve_report(
    report_id: int,
    body: ReportResolveRequest | None = None,
    actor: dict[str, Any] = Depends(require_role("admin", "moderator")),
) -> dict[str, Any]:
    """Resolve a report with optional delete_message or mute_10m action."""
    rep = db.update_report_status(report_id, "resolved", actor["role"])
    if rep is None:
        raise HTTPException(status_code=404, detail="Report not found")
    action = (body.action if body else "none").strip()
    if action in {"delete_message", "delete_and_mute"}:
        row = db.soft_delete_message(rep["message_id"], actor["role"])
        if row is not None:
            hub.broadcast_message_deleted(row["room"], rep["message_id"])
    if action in {"mute_10m", "delete_and_mute"}:
        hub.mute_user(rep["reported_nick"], 10, "Reported message", actor=actor["role"], actor_role=actor["role"], ip=actor["ip"])
    db.add_audit(actor["role"], actor["role"], "report_resolve", target=str(report_id), detail=action, ip=actor["ip"])
    return {"resolved": report_id, "action": action}


@app.post("/api/admin/reports/{report_id}/dismiss")
def admin_dismiss_report(
    report_id: int,
    actor: dict[str, Any] = Depends(require_role("admin", "moderator")),
) -> dict[str, Any]:
    """Dismiss a report."""
    rep = db.update_report_status(report_id, "dismissed", actor["role"])
    if rep is None:
        raise HTTPException(status_code=404, detail="Report not found")
    db.add_audit(actor["role"], actor["role"], "report_dismiss", target=str(report_id), ip=actor["ip"])
    return {"dismissed": report_id}


@app.get("/api/admin/user-reports")
@app.get("/v1/admin/reports")
def admin_list_user_reports(
    status: str = Query(default=""),
    actor: dict[str, Any] = Depends(require_role("admin", "moderator")),
) -> list[dict[str, Any]]:
    """Read-only moderator list of user/conversation/message safety reports."""
    return db.list_user_reports(status=status)


@app.get("/api/admin/wordfilter")
def admin_list_wordfilter(
    actor: dict[str, Any] = Depends(require_role("admin")),
) -> list[dict[str, Any]]:
    """List word filter rules (admin only)."""
    return db.list_word_filter()


@app.post("/api/admin/wordfilter")
def admin_add_wordfilter(
    body: WordFilterRequest,
    actor: dict[str, Any] = Depends(require_role("admin")),
) -> dict[str, Any]:
    """Add or update a word filter rule (admin only)."""
    word = body.word.strip().lower()
    if not word or len(word) > 64:
        raise HTTPException(status_code=400, detail="Word must be 1-64 characters")
    if body.action not in {"block", "mask"}:
        raise HTTPException(status_code=400, detail="Action must be 'block' or 'mask'")
    db.add_word_filter(word, body.action, actor["role"])
    db.add_audit(actor["role"], actor["role"], "wordfilter_add", target=word, detail=body.action, ip=actor["ip"])
    return {"word": word, "action": body.action}


@app.delete("/api/admin/wordfilter/{word}")
def admin_delete_wordfilter(
    word: str,
    actor: dict[str, Any] = Depends(require_role("admin")),
) -> dict[str, Any]:
    """Remove a word from the word filter (admin only)."""
    removed = db.remove_word_filter(word)
    db.add_audit(actor["role"], actor["role"], "wordfilter_delete", target=word, ip=actor["ip"])
    return {"deleted": word, "removed": removed}


@app.post("/api/admin/announce")
def admin_post_announce(
    body: AnnounceRequest,
    actor: dict[str, Any] = Depends(require_role("admin")),
) -> dict[str, Any]:
    """Broadcast an announcement to one room or 'all', optionally pinned."""
    text = body.text.strip()
    if not text or len(text) > 300:
        raise HTTPException(status_code=400, detail="Announcement must be 1-300 characters")
    room = body.room.strip() or "all"
    ann = db.add_announcement(room, text, body.pinned, actor["role"])
    banner = {
        "type": "chat",
        "id": ann["id"],
        "from": "server",
        "room": room,
        "text": text,
        "announcement": True,
        "pinned": body.pinned,
        "ts": ann["ts"],
    }
    if room == "all":
        with hub._lock:
            targets = list(hub._clients.values())
        for t in targets:
            hub._send_safe(t, banner)
    else:
        hub.broadcast(room, banner)
    db.add_audit(actor["role"], actor["role"], "announce", target=room, detail=text[:120], ip=actor["ip"])
    return ann


@app.get("/api/admin/announcements")
def admin_list_announcements(
    actor: dict[str, Any] = Depends(require_role("admin", "moderator")),
) -> list[dict[str, Any]]:
    """List announcements."""
    return db.list_announcements()


@app.delete("/api/admin/announcements/{ann_id}")
def admin_delete_announcement(
    ann_id: int,
    actor: dict[str, Any] = Depends(require_role("admin")),
) -> dict[str, Any]:
    """Unpin/delete an announcement (admin only)."""
    removed = db.delete_announcement(ann_id)
    if not removed:
        raise HTTPException(status_code=404, detail="Announcement not found")
    with hub._lock:
        targets = list(hub._clients.values())
    for t in targets:
        hub._send_safe(t, {"type": "cmd", "name": "announcement_removed", "id": ann_id})
    db.add_audit(actor["role"], actor["role"], "announcement_delete", target=str(ann_id), ip=actor["ip"])
    return {"deleted": ann_id}


@app.get("/api/admin/settings")
def admin_get_settings(
    actor: dict[str, Any] = Depends(require_role("admin")),
) -> dict[str, Any]:
    """Return all editable runtime settings (admin only; never includes secrets)."""
    return db.get_runtime_settings()


@app.put("/api/admin/settings")
def admin_update_settings(
    body: dict[str, Any],
    actor: dict[str, Any] = Depends(require_role("admin")),
) -> dict[str, Any]:
    """Validate and apply runtime settings without restart (admin only)."""
    try:
        new_settings, changes = db.update_settings(body, actor["role"])
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    for key, (old_val, new_val) in changes.items():
        db.add_audit(
            actor["role"],
            actor["role"],
            "setting_change",
            target=key,
            detail=f"{old_val!r} -> {new_val!r}",
            ip=actor["ip"],
        )
        hub.emit_admin_event(
            "setting_changed",
            key=key,
            old=old_val,
            new=new_val,
            by=actor["role"],
        )
    return {"settings": new_settings, "changed": list(changes.keys())}


@app.get("/api/admin/files")
def admin_list_files(
    actor: dict[str, Any] = Depends(require_role("admin", "moderator")),
) -> dict[str, Any]:
    """List uploaded files and total storage used."""
    items = db.list_files()
    total_bytes = sum(int(f.get("size") or 0) for f in items)
    return {"files": items, "total_bytes": total_bytes}


@app.delete("/api/admin/files/{file_id}")
def admin_delete_file(
    file_id: str,
    actor: dict[str, Any] = Depends(require_role("admin")),
) -> dict[str, Any]:
    """Delete an uploaded file from disk and database (admin only)."""
    if not file_id.isalnum():
        raise HTTPException(status_code=400, detail="Invalid file id")
    row = db.delete_file_record(file_id)
    if row is None:
        raise HTTPException(status_code=404, detail="File not found")
    with file_manager._lock:
        file_manager._completed.pop(file_id, None)
    file_manager.delete_stored_file(str(row["path"]))
    db.add_audit(
        actor["role"],
        actor["role"],
        "file_delete",
        target=file_id,
        detail=row["name"],
        ip=actor["ip"],
    )
    return {"deleted": file_id}


@app.get("/api/admin/overview")
def admin_overview(
    actor: dict[str, Any] = Depends(require_role("admin", "moderator")),
) -> dict[str, Any]:
    """Return high-level server KPIs, 24h message chart data, and system status."""
    snap = netstats.snapshot()
    db_stats = db.get_db_overview_stats()
    with hub._lock:
        clients = list(hub._clients.values())
        active_rooms = len(hub._rooms)
    tcp_count = sum(1 for c in clients if c.kind == "tcp")
    ws_count = sum(1 for c in clients if c.kind != "tcp")
    violations = sum(int(c.get("violations") or 0) for c in snap["connections"])
    return {
        "online_total": len(clients),
        "online_tcp": tcp_count,
        "online_ws": ws_count,
        "active_rooms": active_rooms,
        "messages_24h": db_stats["messages_24h"],
        "messages_per_hour": db_stats["messages_per_hour"],
        "top_rooms": db_stats["top_rooms"],
        "open_reports": db_stats["open_reports"],
        "active_bans": db_stats["active_bans"],
        "active_mutes": db_stats["active_mutes"],
        "rate_limit_violations": violations,
        "total_bytes_in": snap["total_bytes_in"],
        "total_bytes_out": snap["total_bytes_out"],
        "uptime_sec": snap["uptime"],
        "db_status": "ok" if db.check_db() else "error",
        "deployment_mode": db_stats["deployment_mode"],
    }


class DangerConfirmRequest(BaseModel):
    confirm: str


@app.post("/api/admin/danger/disconnect-all")
def admin_danger_disconnect_all(
    body: DangerConfirmRequest,
    actor: dict[str, Any] = Depends(require_role("admin")),
) -> dict[str, Any]:
    """Disconnect all connected chat clients after typed confirmation."""
    if body.confirm.strip() != "DISCONNECT ALL":
        raise HTTPException(status_code=400, detail="Type 'DISCONNECT ALL' to confirm")
    count = hub.disconnect_all("Server disconnected all users (admin action)")
    db.add_audit(actor["role"], actor["role"], "danger_disconnect_all", detail=f"count={count}", ip=actor["ip"])
    return {"disconnected": count}


@app.post("/api/admin/danger/clear-history")
def admin_danger_clear_history(
    body: DangerConfirmRequest,
    actor: dict[str, Any] = Depends(require_role("admin")),
) -> dict[str, Any]:
    """Clear all stored chat message history after typed confirmation."""
    if body.confirm.strip() != "CLEAR ALL HISTORY":
        raise HTTPException(status_code=400, detail="Type 'CLEAR ALL HISTORY' to confirm")
    deleted = db.clear_all_messages()
    db.add_audit(actor["role"], actor["role"], "danger_clear_history", detail=f"deleted={deleted}", ip=actor["ip"])
    return {"deleted": deleted}


@app.websocket("/ws/admin")
async def ws_admin_stream(websocket: WebSocket) -> None:
    """Stream live admin moderation events and send initial snapshot."""
    if not _is_ws_origin_allowed(websocket):
        await websocket.close(code=1008)
        return
    token = websocket.query_params.get("token")
    if _get_token_session(token) is None:
        await websocket.close(code=1008)
        return

    await websocket.accept()
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    def on_ev(ev: dict[str, Any]) -> None:
        try:
            loop.call_soon_threadsafe(queue.put_nowait, ev)
        except RuntimeError:
            pass

    hub.subscribe_admin(on_ev)
    disconnect_task = asyncio.create_task(websocket.receive())
    try:
        await websocket.send_json(
            {
                "type": "snapshot",
                "users": hub.get_admin_users(),
                "bans": db.list_bans(),
                "mutes": db.list_mutes(),
            }
        )
        while True:
            q_task = asyncio.create_task(queue.get())
            done, _ = await asyncio.wait(
                {q_task, disconnect_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if disconnect_task in done:
                q_task.cancel()
                break
            await websocket.send_json(q_task.result())
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        disconnect_task.cancel()
        hub.unsubscribe_admin(on_ev)


@app.websocket("/ws/stats")
async def ws_stats(websocket: WebSocket) -> None:
    """Push live connection stats and application logs every second (admin only)."""
    if not _is_ws_origin_allowed(websocket):
        await websocket.close(code=1008)
        return
    token = websocket.query_params.get("token")
    if not _verify_admin_token(token):
        await websocket.close(code=1008)
        return

    await websocket.accept()
    try:
        while True:
            await websocket.send_json(
                {"stats": netstats.snapshot(), "logs": get_app_logs()[-100:]}
            )
            await asyncio.sleep(1.0)
    except (WebSocketDisconnect, RuntimeError):
        pass


@app.websocket("/ws/events")
async def ws_events(websocket: WebSocket) -> None:
    """Stream socket lifecycle events live to the browser over WebSocket (admin only)."""
    if not _is_ws_origin_allowed(websocket):
        await websocket.close(code=1008)
        return
    token = websocket.query_params.get("token")
    if not _verify_admin_token(token):
        await websocket.close(code=1008)
        return

    await websocket.accept()
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    # Bridge the TCP server's OS threads into FastAPI's asyncio event loop safely
    def on_event(event: dict[str, Any]) -> None:
        loop.call_soon_threadsafe(queue.put_nowait, event)

    subscribe(on_event)
    try:
        # Send up to the last 100 historical events on initial connect
        recent = get_events(since_id=0)[-100:]
        last_id = 0
        for event in recent:
            await websocket.send_json(event)
            last_id = event["id"]

        # Wait for either a new event from the queue or a client disconnect
        disconnect_task = asyncio.create_task(websocket.receive())
        try:
            while True:
                queue_task = asyncio.create_task(queue.get())
                done, _ = await asyncio.wait(
                    {queue_task, disconnect_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if disconnect_task in done:
                    queue_task.cancel()
                    break
                event = queue_task.result()
                if event["id"] <= last_id:
                    continue
                await websocket.send_json(event)
                last_id = event["id"]
        finally:
            disconnect_task.cancel()
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        unsubscribe(on_event)


class WebClient(Client):
    """ChatHub client backed by a FastAPI WebSocket and an asyncio.Queue."""

    def __init__(
        self,
        nickname: str,
        addr: str,
        loop: asyncio.AbstractEventLoop,
        queue: asyncio.Queue[str | None],
    ) -> None:
        self._loop = loop
        self._queue = queue
        super().__init__(
            nickname=nickname,
            kind="web",
            addr=addr,
            send=self.send_message,
            close=self.close_connection,
            room=DEFAULT_ROOM,
        )

    def send_message(self, message_dict: dict[str, Any]) -> None:
        """Thread-safe send: enqueue JSON text onto the WebSocket's asyncio loop."""
        msg_type = str(message_dict["type"])
        fields = {k: v for k, v in message_dict.items() if k != "type"}
        wire = build(msg_type, **fields).rstrip("\n")
        try:
            self._loop.call_soon_threadsafe(self._queue.put_nowait, wire)
        except RuntimeError:
            pass

    def close_connection(self) -> None:
        """Signal the writer task to drain queued messages and close the WebSocket."""
        try:
            self._loop.call_soon_threadsafe(self._queue.put_nowait, None)
        except RuntimeError:
            pass


async def _ws_writer(
    websocket: WebSocket,
    queue: asyncio.Queue[str | None],
    client_ref: list["WebClient | None"],
) -> None:
    """Drain queued JSON strings, send over WebSocket, and count UTF-8 bytes."""
    try:
        while True:
            payload = await queue.get()
            if payload is None:
                await websocket.close()
                break
            await websocket.send_text(payload)
            if client_ref[0] is not None:
                netstats.add_out(client_ref[0], len(payload.encode("utf-8")))
    except (WebSocketDisconnect, RuntimeError):
        pass


@app.websocket("/ws")
async def ws_chat(websocket: WebSocket) -> None:
    """WebSocket chat endpoint sharing the global ChatHub with the TCP server."""
    if not _is_ws_origin_allowed(websocket):
        await websocket.close(code=1008)
        return
    await websocket.accept()
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[str | None] = asyncio.Queue()
    client_ref: list[WebClient | None] = [None]
    writer_task = asyncio.create_task(_ws_writer(websocket, queue, client_ref))

    client_host = websocket.client.host if websocket.client else "unknown"
    client_port = websocket.client.port if websocket.client else 0
    addr_str = f"{client_host}:{client_port}"
    _record_ws_upgrade(websocket, addr_str)
    client: WebClient | None = None

    try:
        while True:
            if client is None:
                try:
                    raw_text = await asyncio.wait_for(websocket.receive_text(), timeout=5.0)
                except asyncio.TimeoutError:
                    await websocket.send_text(
                        build("error", text="Authentication timed out.").rstrip("\n")
                    )
                    await websocket.close(code=1008)
                    return
            else:
                raw_text = await websocket.receive_text()
            raw_bytes = len(raw_text.encode("utf-8"))
            if raw_bytes > 65536:
                log_app("WARN", f"WebSocket message exceeded 64 KB from {addr_str}")
                err_wire = build("error", text="Message exceeds maximum line length").rstrip("\n")
                if client is not None:
                    client.send({"type": "error", "text": "Message exceeds maximum line length"})
                else:
                    await websocket.send_text(err_wire)
                continue
            try:
                msg = parse(raw_text)
            except ProtocolError as exc:
                log_app("WARN", f"WebSocket protocol error from {addr_str}: {exc}")
                err_wire = build("error", text=str(exc)).rstrip("\n")
                if client is not None:
                    client.send({"type": "error", "text": str(exc)})
                else:
                    await websocket.send_text(err_wire)
                continue

            if client is None:
                if msg.get("type") != "auth" or not isinstance(msg.get("token"), str):
                    await websocket.send_text(
                        build(
                            "error",
                            text='First message must be {"type":"auth","token":"..."}.',
                        ).rstrip("\n")
                    )
                    await websocket.close(code=1008)
                    return

                res = db.get_session_by_token(msg["token"].strip())
                if res is None:
                    await websocket.send_text(
                        build("error", text="Invalid or expired session token.").rstrip("\n")
                    )
                    await websocket.close(code=1008)
                    return
                sess, user = res
                role = user.get("role", "user")
                candidate = WebClient(
                    nickname=user["username"],
                    addr=addr_str,
                    loop=loop,
                    queue=queue,
                )
                candidate.user_id = user["id"]
                candidate.session_id = sess["id"]
                raw_did = msg.get("device_id")
                if isinstance(raw_did, int) and not isinstance(raw_did, bool):
                    if db.is_device_valid(int(user["id"]), raw_did):
                        candidate.device_id = raw_did
                    else:
                        await websocket.send_text(build("error", text="Device revoked or invalid.").rstrip("\n"))
                        await websocket.close(code=1008)
                        return
                candidate.is_admin = role in {"admin", "moderator"}
                candidate.admin_role = role if role in {"admin", "moderator"} else None
                candidate.protocol = "v2" if msg.get("protocol") == "v2" else "v1"
                try:
                    hub.add_client(candidate)
                except ValueError as exc:
                    await websocket.send_text(
                        build("error", text=str(exc)).rstrip("\n")
                    )
                    await websocket.close(code=1008)
                    return
                client = candidate
                client_ref[0] = candidate
                netstats.add_in(client, raw_bytes)
                candidate.send({"type": "ready", "user": user, "protocol": candidate.protocol})
                continue

            netstats.add_in(client, raw_bytes)
            hub.handle_message(client, msg)
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        if client is not None:
            hub.remove_client(client)
        try:
            queue.put_nowait(None)
        except RuntimeError:
            pass
        try:
            await writer_task
        except Exception:
            writer_task.cancel()

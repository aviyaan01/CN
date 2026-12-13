"""FastAPI entrypoint for NetChat (Phase 1B: Socket lifecycle panel).

Starts the threaded raw TCP server on startup and exposes REST + WebSocket
endpoints so the browser lifecycle panel can watch socket events in real time.
"""

import asyncio
import base64
from collections import deque
from contextlib import asynccontextmanager
import hashlib
import hmac
from pathlib import Path
import secrets
import socket
import threading
import time
from typing import Any
from urllib.parse import urlparse

from fastapi import FastAPI, Header, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app import backlog_lab, netstats, nettools
from app.config import (
    ADMIN_PASSWORD,
    BACKLOG,
    ENABLE_LAB,
    ENABLE_NETWORK_TOOLS,
    ENABLE_TCP_SERVER,
    FRONTEND_ORIGINS,
    HOST,
    TCP_PORT,
    WEB_PORT,
)
from app.crypto import load_or_create_server_key
from app.db import check_db, init_db
from app.events import get_app_logs, get_events, log_app, subscribe, unsubscribe
from app.filetransfer import file_manager
from app.hub import DEFAULT_ROOM, Client, hub
from app.protocol import ProtocolError, build, parse
from app.tcp_server import start_server

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"

# In-memory admin tokens for the /lifecycle panel: {token: expiry_timestamp}
_TOKEN_TTL_SECONDS = 3600
_admin_tokens: dict[str, float] = {}
_tokens_lock = threading.Lock()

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


def _verify_admin_token(token: str | None) -> bool:
    """Return True if the admin token exists and has not expired."""
    if not token:
        return False
    now = time.time()
    with _tokens_lock:
        expiry = _admin_tokens.get(token)
        if expiry is None:
            return False
        if expiry <= now:
            del _admin_tokens[token]
            return False
        return True


def _require_admin_header(authorization: str | None = Header(default=None)) -> None:
    """FastAPI dependency that checks the Authorization header for a valid token."""
    token = None
    if authorization:
        token = (
            authorization[7:].strip()
            if authorization.lower().startswith("bearer ")
            else authorization.strip()
        )
    if not _verify_admin_token(token):
        raise HTTPException(status_code=401, detail="Admin authentication required")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialize SQLite, RSA keys, heartbeat, and optional TCP server on boot."""
    init_db()
    load_or_create_server_key()
    hub.start_heartbeat()
    if ENABLE_TCP_SERVER:
        tcp_thread = threading.Thread(target=start_server, daemon=True, name="tcp-server")
        tcp_thread.start()
    yield


app = FastAPI(title="NetChat", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=FRONTEND_ORIGINS,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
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
def health() -> dict[str, str]:
    """Health check endpoint for Render/Railway and Neon DB connectivity."""
    return {"status": "ok", "db": "ok" if check_db() else "error"}


@app.get("/")
def chat_page() -> FileResponse:
    """Serve the browser chat UI."""
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/lifecycle")
def lifecycle_page() -> FileResponse:
    """Serve the Socket Lifecycle Panel HTML page."""
    return FileResponse(STATIC_DIR / "lifecycle.html")


@app.get("/dashboard")
def dashboard_page() -> FileResponse:
    """Serve the Admin Network Dashboard HTML page."""
    return FileResponse(STATIC_DIR / "dashboard.html")


@app.get("/architecture")
def architecture_page() -> FileResponse:
    """Serve the NetChat architecture diagram page."""
    return FileResponse(STATIC_DIR / "architecture.html")


@app.get("/network-lab")
def network_lab_page() -> FileResponse:
    """Serve the admin-only Network Lab diagnostics page."""
    if not ENABLE_NETWORK_TOOLS:
        raise HTTPException(status_code=404, detail="Network tools disabled")
    return FileResponse(STATIC_DIR / "network-lab.html")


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


@app.get("/files/{file_id}")
def download_file(file_id: str) -> FileResponse:
    """Serve an uploaded file as an attachment, strictly inside uploads/."""
    resolved = file_manager.resolve_file(file_id)
    if resolved is None:
        raise HTTPException(status_code=404, detail="File not found")
    path, safe_name = resolved
    return FileResponse(
        path=str(path),
        filename=safe_name,
        media_type="application/octet-stream",
    )


@app.post("/api/admin/login")
def admin_login(body: AdminLoginRequest) -> dict[str, Any]:
    """Verify admin password and issue a temporary bearer token."""
    if not hmac.compare_digest(
        body.password.encode("utf-8"), ADMIN_PASSWORD.encode("utf-8")
    ):
        raise HTTPException(status_code=401, detail="Invalid admin password")

    token = secrets.token_urlsafe(32)
    with _tokens_lock:
        _admin_tokens[token] = time.time() + _TOKEN_TTL_SECONDS
    return {"token": token, "expires_in": _TOKEN_TTL_SECONDS}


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
    nickname: str, authorization: str | None = Header(default=None)
) -> dict[str, Any]:
    """Kick an online user from the admin dashboard."""
    _require_admin_header(authorization)
    ok = hub.kick_by_nickname(nickname, actor="dashboard-admin")
    if not ok:
        raise HTTPException(status_code=404, detail=f"User '{nickname}' not found")
    return {"kicked": nickname}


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
                if msg.get("type") != "join" or not isinstance(msg.get("user"), str):
                    await websocket.send_text(
                        build(
                            "error",
                            text='First message must be {"type":"join","user":"name"}.',
                        ).rstrip("\n")
                    )
                    return

                candidate = WebClient(
                    nickname=msg["user"].strip(),
                    addr=addr_str,
                    loop=loop,
                    queue=queue,
                )
                try:
                    hub.add_client(candidate)
                except ValueError as exc:
                    await websocket.send_text(
                        build("error", text=str(exc)).rstrip("\n")
                    )
                    return
                client = candidate
                client_ref[0] = candidate
                netstats.add_in(client, raw_bytes)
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

"""FastAPI entrypoint for NetChat (Phase 1B: Socket lifecycle panel).

Starts the threaded raw TCP server on startup and exposes REST + WebSocket
endpoints so the browser lifecycle panel can watch socket events in real time.
"""

import asyncio
from contextlib import asynccontextmanager
import hmac
from pathlib import Path
import secrets
import threading
import time
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app.config import ADMIN_PASSWORD, BACKLOG, HOST, TCP_PORT, WEB_PORT
from app.db import init_db
from app.events import get_events, subscribe, unsubscribe
from app.hub import DEFAULT_ROOM, Client, hub
from app.protocol import ProtocolError, build, parse
from app.tcp_server import start_server

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"

# In-memory admin tokens for the /lifecycle panel: {token: expiry_timestamp}
_TOKEN_TTL_SECONDS = 3600
_admin_tokens: dict[str, float] = {}
_tokens_lock = threading.Lock()


class AdminLoginRequest(BaseModel):
    password: str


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
    """Initialize SQLite and start the threaded TCP server when FastAPI boots."""
    init_db()
    tcp_thread = threading.Thread(target=start_server, daemon=True, name="tcp-server")
    tcp_thread.start()
    yield


app = FastAPI(title="NetChat", lifespan=lifespan)

# Serve static assets (CSS, JS, HTML) from /static
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
def chat_page() -> FileResponse:
    """Serve the browser chat UI."""
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/lifecycle")
def lifecycle_page() -> FileResponse:
    """Serve the Socket Lifecycle Panel HTML page."""
    return FileResponse(STATIC_DIR / "lifecycle.html")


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


@app.websocket("/ws/events")
async def ws_events(websocket: WebSocket) -> None:
    """Stream socket lifecycle events live to the browser over WebSocket (admin only)."""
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


async def _ws_writer(websocket: WebSocket, queue: asyncio.Queue[str | None]) -> None:
    """Drain queued JSON strings and send them over the WebSocket."""
    try:
        while True:
            payload = await queue.get()
            if payload is None:
                await websocket.close()
                break
            await websocket.send_text(payload)
    except (WebSocketDisconnect, RuntimeError):
        pass


@app.websocket("/ws")
async def ws_chat(websocket: WebSocket) -> None:
    """WebSocket chat endpoint sharing the global ChatHub with the TCP server."""
    await websocket.accept()
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[str | None] = asyncio.Queue()
    writer_task = asyncio.create_task(_ws_writer(websocket, queue))

    client_host = websocket.client.host if websocket.client else "unknown"
    client_port = websocket.client.port if websocket.client else 0
    addr_str = f"{client_host}:{client_port}"
    client: WebClient | None = None

    try:
        while True:
            raw_text = await websocket.receive_text()
            try:
                msg = parse(raw_text)
            except ProtocolError as exc:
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
                continue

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

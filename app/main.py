"""FastAPI entrypoint for NetChat (Phase 1B: Socket lifecycle panel).

Starts the threaded raw TCP server on startup and exposes REST + WebSocket
endpoints so the browser lifecycle panel can watch socket events in real time.
"""

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
import threading
from typing import Any

from fastapi import FastAPI, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.config import BACKLOG, HOST, TCP_PORT, WEB_PORT
from app.events import get_events, subscribe, unsubscribe
from app.tcp_server import start_server

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Start the threaded TCP server in the background when FastAPI boots."""
    tcp_thread = threading.Thread(target=start_server, daemon=True, name="tcp-server")
    tcp_thread.start()
    yield


app = FastAPI(title="NetChat", lifespan=lifespan)

# Serve static assets (CSS, JS, HTML) from /static
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/lifecycle")
def lifecycle_page() -> FileResponse:
    """Serve the Socket Lifecycle Panel HTML page."""
    return FileResponse(STATIC_DIR / "lifecycle.html")


# TODO: Add admin protection for /api/server-info, /api/events, and /ws/events in Phase 4.


@app.get("/api/server-info")
def server_info() -> dict[str, Any]:
    """Return TCP/Web server configuration and socket family metadata."""
    return {
        "host": HOST,
        "tcp_port": TCP_PORT,
        "web_port": WEB_PORT,
        "backlog": BACKLOG,
        "address_family": "AF_INET (IPv4)",
        "socket_type": "SOCK_STREAM (TCP)",
    }


@app.get("/api/events")
def list_events(since: int = Query(default=0, ge=0)) -> list[dict[str, Any]]:
    """Return socket lifecycle events with id greater than `since`."""
    return get_events(since_id=since)


@app.websocket("/ws/events")
async def ws_events(websocket: WebSocket) -> None:
    """Stream socket lifecycle events live to the browser over WebSocket."""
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

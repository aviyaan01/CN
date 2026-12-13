"""Thread-safe network event log for NetChat.

Records low-level socket lifecycle events (socket, bind, listen, accept,
recv, send, close) so they can be printed to the console and streamed to
observers in later phases.
"""

from collections import deque
from datetime import datetime, timezone
import threading
from typing import Any, Callable

# Keep the most recent 500 events in memory
_events: deque[dict[str, Any]] = deque(maxlen=500)
_events_lock = threading.Lock()
_next_id = 1

# Subscribers notified whenever a new event is logged
_subscribers: list[Callable[[dict[str, Any]], None]] = []
_subscribers_lock = threading.Lock()


def _format_addr(addr: Any) -> str | None:
    """Convert an (ip, port) tuple or string into an 'ip:port' string."""
    if addr is None:
        return None
    if isinstance(addr, tuple) and len(addr) >= 2:
        return f"{addr[0]}:{addr[1]}"
    return str(addr)


def log_event(
    step: str,
    detail: str = "",
    addr: Any = None,
    nbytes: int | None = None,
    raw: bytes | str | None = None,
    text: str | None = None,
) -> dict[str, Any]:
    """Append a network event to the log, print it, and notify subscribers."""
    global _next_id

    raw_preview: str | None = None
    if raw is not None:
        raw_preview = (repr(raw) if isinstance(raw, (bytes, bytearray)) else str(raw))[:80]

    event = {
        "id": 0,  # Assigned under the lock below
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "step": step,
        "addr": _format_addr(addr),
        "nbytes": nbytes,
        "raw": raw_preview,
        "text": text,
        "detail": detail,
    }

    with _events_lock:
        event["id"] = _next_id
        _next_id += 1
        _events.append(event)

    # Print a readable single-line summary to the server console
    parts = [f"[{event['id']}]", step.upper()]
    if event["addr"]:
        parts.append(f"addr={event['addr']}")
    if nbytes is not None:
        parts.append(f"bytes={nbytes}")
    if detail:
        parts.append(f"({detail})")
    if text is not None:
        parts.append(f"text={text!r}")
    print(" ".join(parts), flush=True)

    # Copy subscribers under lock, then invoke callbacks outside the lock
    with _subscribers_lock:
        callbacks = list(_subscribers)

    for cb in callbacks:
        try:
            cb(event)
        except Exception:
            # Never let a subscriber error break the networking thread
            pass

    return event


def get_events(since_id: int = 0) -> list[dict[str, Any]]:
    """Return all stored events with id greater than since_id."""
    with _events_lock:
        return [e for e in _events if e["id"] > since_id]


def subscribe(callback: Callable[[dict[str, Any]], None]) -> None:
    """Register a callback to be called on every new event."""
    with _subscribers_lock:
        if callback not in _subscribers:
            _subscribers.append(callback)


def unsubscribe(callback: Callable[[dict[str, Any]], None]) -> None:
    """Remove a previously registered event callback."""
    with _subscribers_lock:
        if callback in _subscribers:
            _subscribers.remove(callback)


# Application-level log (join, leave, kick, ban, auth, timeout, protocol errors)
_app_logs: deque[dict[str, Any]] = deque(maxlen=300)
_app_logs_lock = threading.Lock()
_next_app_log_id = 1


def log_app(level: str, message: str) -> dict[str, Any]:
    """Append an application-level log entry to the in-memory ring buffer."""
    global _next_app_log_id
    entry = {
        "id": 0,
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "level": level.upper(),
        "message": message,
    }
    with _app_logs_lock:
        entry["id"] = _next_app_log_id
        _next_app_log_id += 1
        _app_logs.append(entry)
    print(f"[APP:{entry['level']}] {message}", flush=True)
    return entry


def get_app_logs(since_id: int = 0) -> list[dict[str, Any]]:
    """Return application log entries with id greater than since_id."""
    with _app_logs_lock:
        return [e for e in _app_logs if e["id"] > since_id]

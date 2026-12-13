"""Thread-safe connection statistics registry for NetChat (Phase 6).

Tracks per-connection byte/message counts, last_seen timestamps, and
ping/pong round-trip latency, plus server-wide totals.
"""

import threading
import time
from typing import Any

_lock = threading.Lock()
_server_start = time.time()
_next_conn_id = 1
_total_connections = 0
_total_bytes_in = 0
_total_bytes_out = 0

# Keyed by id(client) -> dict of connection stats + client reference
_connections: dict[int, dict[str, Any]] = {}


def register(client: Any) -> None:
    """Register a newly joined client in the stats table."""
    global _next_conn_id, _total_connections
    now = time.time()
    kind_label = "websocket" if getattr(client, "kind", "") == "web" else getattr(client, "kind", "tcp")

    with _lock:
        conn_id = _next_conn_id
        _next_conn_id += 1
        _total_connections += 1
        _connections[id(client)] = {
            "id": conn_id,
            "client": client,
            "nickname": client.nickname,
            "kind": kind_label,
            "addr": client.addr,
            "connected_at": now,
            "bytes_in": 0,
            "bytes_out": 0,
            "msgs_in": 0,
            "msgs_out": 0,
            "last_seen": now,
            "latency_ms": None,
            "violations": 0,
        }


def unregister(client: Any) -> None:
    """Remove a disconnected client from active connections."""
    with _lock:
        _connections.pop(id(client), None)


def add_in(client: Any, nbytes: int, count_msg: bool = True) -> None:
    """Record incoming bytes (and optionally a message) for a client."""
    global _total_bytes_in
    now = time.time()
    with _lock:
        _total_bytes_in += nbytes
        entry = _connections.get(id(client))
        if entry is not None:
            entry["bytes_in"] += nbytes
            if count_msg:
                entry["msgs_in"] += 1
            entry["last_seen"] = now


def add_out(client: Any, nbytes: int, count_msg: bool = True) -> None:
    """Record outgoing bytes (and optionally a message) for a client."""
    global _total_bytes_out
    with _lock:
        _total_bytes_out += nbytes
        entry = _connections.get(id(client))
        if entry is not None:
            entry["bytes_out"] += nbytes
            if count_msg:
                entry["msgs_out"] += 1


def touch(client: Any) -> None:
    """Update last_seen timestamp when any message arrives from a client."""
    now = time.time()
    with _lock:
        entry = _connections.get(id(client))
        if entry is not None:
            entry["last_seen"] = now


def set_latency(client: Any, latency_ms: float) -> None:
    """Store the latest ping/pong round-trip latency in milliseconds."""
    with _lock:
        entry = _connections.get(id(client))
        if entry is not None:
            entry["latency_ms"] = round(latency_ms, 1)


def add_violation(client: Any) -> None:
    """Increment the rate-limit violation counter for a client."""
    with _lock:
        entry = _connections.get(id(client))
        if entry is not None:
            entry["violations"] += 1


def get_stale_clients(timeout_seconds: float) -> list[Any]:
    """Return clients whose last_seen is older than timeout_seconds."""
    now = time.time()
    with _lock:
        return [
            entry["client"]
            for entry in _connections.values()
            if (now - entry["last_seen"]) > timeout_seconds
        ]


def snapshot() -> dict[str, Any]:
    """Return a JSON-serializable snapshot of all active connections and totals."""
    now = time.time()
    with _lock:
        conns = [
            {
                "id": e["id"],
                "nickname": e["nickname"],
                "kind": e["kind"],
                "addr": e["addr"],
                "connected_at": e["connected_at"],
                "connected_for": max(0, int(now - e["connected_at"])),
                "bytes_in": e["bytes_in"],
                "bytes_out": e["bytes_out"],
                "msgs_in": e["msgs_in"],
                "msgs_out": e["msgs_out"],
                "last_seen": e["last_seen"],
                "latency_ms": e["latency_ms"],
                "violations": e["violations"],
            }
            for e in _connections.values()
        ]
        return {
            "uptime": max(0, int(now - _server_start)),
            "total_connections": _total_connections,
            "current_connections": len(conns),
            "total_bytes_in": _total_bytes_in,
            "total_bytes_out": _total_bytes_out,
            "connections": conns,
        }

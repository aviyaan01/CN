"""Isolated TCP listen(backlog) lab experiment for NetChat (Phase 10C).

Creates a temporary listening socket on 127.0.0.1:0 so the main chat
server socket on port 55555 is never touched.
"""

import platform
import socket
import threading
import time
from typing import Any, Callable

from app.events import log_event

_MAX_EXPERIMENT_SECONDS = 15.0
_CONNECT_TIMEOUT_SECONDS = 1.5
_CLIENT_STAGGER_SECONDS = 0.1
_SLOW_ACCEPT_INTERVAL = 0.5

_state_lock = threading.Lock()
_is_running = False

_subs_lock = threading.Lock()
_subscribers: list[Callable[[dict[str, Any]], None]] = []


class LabBusyError(Exception):
    """Raised when a backlog experiment is already in progress."""


def subscribe(cb: Callable[[dict[str, Any]], None]) -> None:
    """Register a callback for live backlog lab events."""
    with _subs_lock:
        if cb not in _subscribers:
            _subscribers.append(cb)


def unsubscribe(cb: Callable[[dict[str, Any]], None]) -> None:
    """Unregister a backlog lab callback."""
    with _subs_lock:
        if cb in _subscribers:
            _subscribers.remove(cb)


def _emit(event: dict[str, Any]) -> None:
    """Broadcast an event to all /ws/lab subscribers outside the lock."""
    with _subs_lock:
        cbs = list(_subscribers)
    for cb in cbs:
        try:
            cb(event)
        except Exception:
            pass


def start_experiment(backlog: int, clients: int, mode: str) -> None:
    """Validate parameters and launch the isolated backlog experiment thread."""
    global _is_running
    if not (1 <= backlog <= 20):
        raise ValueError("backlog must be between 1 and 20")
    if not (1 <= clients <= 30):
        raise ValueError("clients must be between 1 and 30")
    if mode not in {"no_accept", "slow_accept"}:
        raise ValueError("mode must be 'no_accept' or 'slow_accept'")

    with _state_lock:
        if _is_running:
            raise LabBusyError("A backlog experiment is already running.")
        _is_running = True

    threading.Thread(
        target=_run_experiment,
        args=(backlog, clients, mode),
        daemon=True,
        name="backlog-lab",
    ).start()


def _run_experiment(backlog: int, clients: int, mode: str) -> None:
    """Execute the temporary socket backlog test and always clean up sockets."""
    global _is_running
    server_sock: socket.socket | None = None
    client_socks: list[socket.socket] = []
    accepted_socks: list[socket.socket] = []
    socks_lock = threading.Lock()
    stop_event = threading.Event()
    results: list[dict[str, Any]] = []
    results_lock = threading.Lock()
    os_name = platform.system()

    try:
        server_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server_sock.bind(("127.0.0.1", 0))
        port = server_sock.getsockname()[1]
        server_sock.listen(backlog)
        log_event("listen", detail=f"[LAB] backlog={backlog}", addr=f"127.0.0.1:{port}")

        _emit(
            {
                "type": "start",
                "backlog": backlog,
                "clients": clients,
                "mode": mode,
                "port": port,
                "os": os_name,
            }
        )

        deadline = time.monotonic() + _MAX_EXPERIMENT_SECONDS

        if mode == "slow_accept":
            def _slow_acceptor() -> None:
                assert server_sock is not None
                server_sock.settimeout(0.25)
                accepted_count = 0
                while not stop_event.is_set() and time.monotonic() < deadline:
                    time.sleep(_SLOW_ACCEPT_INTERVAL)
                    if stop_event.is_set() or time.monotonic() >= deadline:
                        break
                    try:
                        conn, _ = server_sock.accept()
                        with socks_lock:
                            accepted_socks.append(conn)
                        accepted_count += 1
                        _emit({"type": "accept", "accepted": accepted_count})
                    except socket.timeout:
                        continue
                    except OSError:
                        break

            threading.Thread(target=_slow_acceptor, daemon=True).start()

        def _probe_client(idx: int) -> None:
            csock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            with socks_lock:
                client_socks.append(csock)
            csock.settimeout(_CONNECT_TIMEOUT_SECONDS)
            t0 = time.perf_counter()
            status = "refused"
            try:
                csock.connect(("127.0.0.1", port))
                status = "connected"
            except (socket.timeout, TimeoutError):
                status = "timeout"
            except OSError:
                status = "refused"
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)

            ev = {
                "type": "client",
                "index": idx,
                "result": status,
                "ms": elapsed_ms,
                "ts": time.time(),
            }
            with results_lock:
                results.append(ev)
            _emit(ev)

        threads: list[threading.Thread] = []
        for idx in range(1, clients + 1):
            if time.monotonic() >= deadline:
                break
            t = threading.Thread(target=_probe_client, args=(idx,), daemon=True)
            t.start()
            threads.append(t)
            time.sleep(_CLIENT_STAGGER_SECONDS)

        for t in threads:
            remaining = max(0.05, deadline - time.monotonic())
            t.join(timeout=remaining)

        with results_lock:
            queued = sum(1 for r in results if r["result"] == "connected")
            dropped = len(results) - queued

        _emit(
            {
                "type": "summary",
                "queued": queued,
                "dropped": dropped,
                "os": os_name,
            }
        )
    finally:
        stop_event.set()
        with socks_lock:
            all_socks = client_socks + accepted_socks
        for s in all_socks:
            try:
                s.close()
            except OSError:
                pass
        if server_sock is not None:
            try:
                server_sock.close()
            except OSError:
                pass
        with _state_lock:
            _is_running = False

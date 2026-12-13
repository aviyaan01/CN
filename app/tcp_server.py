"""Raw TCP chat server for NetChat (Phase 1: plain-text UTF-8).

Demonstrates core TCP socket calls (socket, setsockopt, bind, listen, accept,
recv, sendall, close) using one daemon thread per connected client.
"""

import socket
import threading

from app.config import BACKLOG, HOST, TCP_PORT
from app.events import log_event

# Connected clients mapped as {nickname: socket}; guarded by _clients_lock
_clients: dict[str, socket.socket] = {}
_clients_lock = threading.Lock()


def _format_addr(addr: tuple[str, int]) -> str:
    """Format a (host, port) tuple as 'host:port'."""
    return f"{addr[0]}:{addr[1]}"


def _get_peer_addr(conn: socket.socket) -> str | None:
    """Safely return the remote 'ip:port' string for a socket, if available."""
    try:
        return _format_addr(conn.getpeername())
    except OSError:
        return None


def broadcast(message: str, exclude_nick: str | None = None) -> None:
    """Send a UTF-8 message to all connected clients except exclude_nick."""
    payload = message.encode("utf-8")

    # Copy the client list under the lock so we do not hold the lock during I/O
    with _clients_lock:
        targets = list(_clients.items())

    for nick, client_conn in targets:
        if nick == exclude_nick:
            continue
        peer = _get_peer_addr(client_conn)
        try:
            # sendall() guarantees the entire UTF-8 byte buffer is sent over TCP
            client_conn.sendall(payload)
            log_event(
                "send",
                detail=f"to={nick}",
                addr=peer,
                nbytes=len(payload),
                raw=payload,
                text=message,
            )
        except OSError:
            # Remove and close unreachable clients so future broadcasts stay clean
            with _clients_lock:
                if _clients.get(nick) is client_conn:
                    del _clients[nick]
            try:
                client_conn.close()
            except OSError:
                pass


def handle(conn: socket.socket, addr: tuple[str, int]) -> None:
    """Handle one TCP client lifecycle: nickname registration, chat loop, cleanup."""
    addr_str = _format_addr(addr)
    nickname: str | None = None
    joined = False

    try:
        # First recv() reads the client's chosen nickname
        first_data = conn.recv(1024)
        if not first_data:
            return

        proposed_nick = first_data.decode("utf-8", errors="replace").strip()
        log_event(
            "recv",
            detail="nickname",
            addr=addr_str,
            nbytes=len(first_data),
            raw=first_data,
            text=proposed_nick,
        )

        # Reject empty or duplicate nicknames before registering the client
        with _clients_lock:
            if not proposed_nick or proposed_nick in _clients:
                reject_msg = "ERROR: Nickname is empty or already taken."
                reject_bytes = reject_msg.encode("utf-8")
                try:
                    # sendall() delivers the rejection reason before closing
                    conn.sendall(reject_bytes)
                    log_event(
                        "send",
                        detail="reject nickname",
                        addr=addr_str,
                        nbytes=len(reject_bytes),
                        raw=reject_bytes,
                        text=reject_msg,
                    )
                except OSError:
                    pass
                return

            _clients[proposed_nick] = conn
            nickname = proposed_nick
            joined = True

        broadcast(f"{nickname} joined", exclude_nick=nickname)

        while True:
            # recv(1024) blocks until up to 1024 bytes arrive or the peer closes
            data = conn.recv(1024)
            if not data:
                # Empty bytes (b"") means the client closed the TCP connection (FIN)
                break

            text = data.decode("utf-8", errors="replace").rstrip("\r\n")
            log_event(
                "recv",
                detail=f"from={nickname}",
                addr=addr_str,
                nbytes=len(data),
                raw=data,
                text=text,
            )

            if text:
                broadcast(f"[{nickname}]: {text}", exclude_nick=nickname)

    except OSError:
        # Network errors (reset, broken pipe, etc.) are handled cleanly in finally
        pass
    finally:
        if joined and nickname is not None:
            with _clients_lock:
                if _clients.get(nickname) is conn:
                    del _clients[nickname]

        try:
            # close() releases the OS socket descriptor and sends TCP FIN
            conn.close()
        except OSError:
            pass

        log_event("close", detail=f"nick={nickname}" if nickname else "", addr=addr_str)

        if joined and nickname is not None:
            broadcast(f"{nickname} left", exclude_nick=nickname)


def start_server() -> None:
    """Create the listening TCP socket and spawn a daemon thread per client."""
    # socket(AF_INET, SOCK_STREAM) creates an IPv4 TCP socket
    server_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    log_event("socket", detail="AF_INET, SOCK_STREAM")

    # setsockopt(SO_REUSEADDR) lets us rebind quickly after a server restart
    server_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)

    # bind() attaches the socket to our configured IP interface and TCP port
    server_sock.bind((HOST, TCP_PORT))
    log_event("bind", addr=f"{HOST}:{TCP_PORT}")

    # listen(BACKLOG) marks the socket passive and sets the pending-connection queue
    server_sock.listen(BACKLOG)
    log_event("listen", detail=f"backlog={BACKLOG}", addr=f"{HOST}:{TCP_PORT}")

    try:
        while True:
            try:
                # accept() blocks until a client completes the 3-way TCP handshake
                conn, addr = server_sock.accept()
                log_event("accept", addr=_format_addr(addr))
                thread = threading.Thread(target=handle, args=(conn, addr), daemon=True)
                thread.start()
            except KeyboardInterrupt:
                raise
            except Exception as exc:
                # One bad client or transient accept error must never stop the server
                print(f"Accept loop error: {exc}", flush=True)
                continue
    except KeyboardInterrupt:
        print("\nShutting down TCP server...", flush=True)
    finally:
        try:
            # close() shuts down the listening server socket on exit
            server_sock.close()
        except OSError:
            pass
        log_event("close", detail="server socket", addr=f"{HOST}:{TCP_PORT}")


if __name__ == "__main__":
    start_server()

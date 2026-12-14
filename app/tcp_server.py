"""Raw TCP chat server for NetChat (Phase 2: JSON line protocol + ChatHub).

Demonstrates TCP socket calls (socket, setsockopt, bind, listen, accept, recv,
sendall, close) while delegating rooms, commands, and broadcasting to ChatHub.
"""

import socket
import threading
from typing import Any

from app.config import BACKLOG, HOST, TCP_PORT
from app import db, netstats
from app.crypto import (
    aes_decrypt,
    get_public_pem,
    load_or_create_server_key,
    rsa_decrypt_key,
)
from app.db import init_db
from app.events import log_app, log_event
from app.hub import DEFAULT_ROOM, Client, hub
from app.protocol import LineBuffer, ProtocolError, build, parse


def _format_addr(addr: tuple[str, int]) -> str:
    """Format a (host, port) tuple as 'host:port'."""
    return f"{addr[0]}:{addr[1]}"


def _send_raw_error(conn: socket.socket, addr_str: str, text: str) -> None:
    """Send a JSON error line to a socket before a TcpClient is registered."""
    wire = build("error", text=text)
    payload = wire.encode("utf-8")
    try:
        # sendall() delivers the full UTF-8 JSON error line over TCP
        conn.sendall(payload)
        log_event(
            "send",
            detail="error",
            addr=addr_str,
            nbytes=len(payload),
            raw=payload,
            text=wire.rstrip("\n"),
        )
    except OSError:
        pass


class TcpClient(Client):
    """ChatHub client backed by a raw TCP socket and a per-client send lock."""

    def __init__(self, nickname: str, conn: socket.socket, addr: str) -> None:
        self._conn = conn
        self._send_lock = threading.Lock()
        self._closed = False
        super().__init__(
            nickname=nickname,
            kind="tcp",
            addr=addr,
            send=self.send_message,
            close=self.close_connection,
            room=DEFAULT_ROOM,
        )

    def send_message(self, message_dict: dict[str, Any]) -> None:
        """Serialize a message dict as JSON+newline and send it over TCP."""
        msg_type = str(message_dict["type"])
        fields = {k: v for k, v in message_dict.items() if k != "type"}
        wire = build(msg_type, **fields)
        payload = wire.encode("utf-8")

        with self._send_lock:
            if self._closed:
                return
            # sendall() guarantees the entire JSON line is written to the socket
            self._conn.sendall(payload)
            netstats.add_out(self, len(payload))

        log_event(
            "send",
            detail=f"to={self.nickname}",
            addr=self.addr,
            nbytes=len(payload),
            raw=payload,
            text=wire.rstrip("\n"),
        )

    def close_connection(self) -> None:
        """Shutdown and close the TCP socket once, logging the close event."""
        with self._send_lock:
            if self._closed:
                return
            self._closed = True

        try:
            # shutdown() immediately wakes any blocking recv() on this socket
            self._conn.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            # close() releases the OS socket descriptor and sends TCP FIN
            self._conn.close()
        except OSError:
            pass

        log_event("close", detail=f"nick={self.nickname}", addr=self.addr)


def handle(conn: socket.socket, addr: tuple[str, int]) -> None:
    """Handle one TCP client: frame lines, register via join, route to ChatHub."""
    addr_str = _format_addr(addr)
    line_buf = LineBuffer()
    client: TcpClient | None = None
    received_any = False
    pending_aes_key: bytes | None = None

    try:
        hello_wire = build("hello", pubkey=get_public_pem())
        conn.sendall(hello_wire.encode("utf-8"))
    except OSError:
        pass

    try:
        while True:
            # recv(1024) blocks until TCP stream bytes arrive or the peer closes
            data = conn.recv(1024)
            if not data:
                # Empty bytes (b"") means the client closed the TCP connection (FIN)
                break
            received_any = True

            is_sensitive = b'"password"' in data or b"/admin" in data or b'"envelope"' in data
            log_event(
                "recv",
                detail=f"from={client.nickname}" if client else "handshake",
                addr=addr_str,
                nbytes=len(data),
                raw=b"<redacted>" if is_sensitive else data,
                text="<redacted e2ee/auth>"
                if is_sensitive
                else data.decode("utf-8", errors="replace").rstrip("\r\n"),
            )

            try:
                lines = line_buf.feed(data)
            except ProtocolError as exc:
                log_app("WARN", f"TCP framing error from {addr_str}: {exc}")
                if client is not None:
                    client.send({"type": "error", "text": str(exc)})
                else:
                    _send_raw_error(conn, addr_str, str(exc))
                continue

            if client is not None:
                netstats.add_in(client, len(data), count_msg=False)

            for line in lines:
                try:
                    msg = parse(line)
                except ProtocolError as exc:
                    log_app("WARN", f"TCP protocol error from {addr_str}: {exc}")
                    if client is not None:
                        client.send({"type": "error", "text": str(exc)})
                    else:
                        _send_raw_error(conn, addr_str, str(exc))
                    continue

                if client is None:
                    mtype = msg.get("type")
                    if mtype == "key":
                        try:
                            pending_aes_key = rsa_decrypt_key(str(msg.get("enc_key", "")))
                            conn.sendall(build("key", ok=True).encode("utf-8"))
                        except Exception as exc:
                            _send_raw_error(conn, addr_str, f"Key exchange failed: {exc}")
                            return
                        continue

                    if mtype == "login":
                        if pending_aes_key is None or msg.get("enc") is not True:
                            _send_raw_error(
                                conn,
                                addr_str,
                                "Encryption handshake (hello/key) required before login.",
                            )
                            return
                        try:
                            pw_plain = aes_decrypt(pending_aes_key, str(msg.get("password", "")))
                        except Exception:
                            _send_raw_error(conn, addr_str, "Failed to decrypt login password.")
                            return
                        user, err = db.authenticate_user(str(msg.get("username", "")), pw_plain)
                        if user is None:
                            _send_raw_error(conn, addr_str, err or "Invalid username or password")
                            return
                        raw_token, sess = db.create_session(user["id"], "TCP Client", addr[0])
                        role = user.get("role", "user")
                        candidate = TcpClient(nickname=user["username"], conn=conn, addr=addr_str)
                        candidate.user_id = user["id"]
                        candidate.session_id = sess["id"]
                        candidate.aes_key = pending_aes_key
                        candidate.is_admin = role in {"admin", "moderator"}
                        candidate.admin_role = role if role in {"admin", "moderator"} else None
                        try:
                            hub.add_client(candidate)
                        except ValueError as exc:
                            _send_raw_error(conn, addr_str, str(exc))
                            return
                        client = candidate
                        netstats.add_in(client, len(data), count_msg=True)
                        client.send({"type": "ready", "user": user, "token": raw_token})
                        continue

                    if mtype == "auth" and isinstance(msg.get("token"), str):
                        res = db.get_session_by_token(msg["token"].strip())
                        if res is None:
                            _send_raw_error(conn, addr_str, "Invalid or expired session token.")
                            return
                        sess, user = res
                        role = user.get("role", "user")
                        candidate = TcpClient(nickname=user["username"], conn=conn, addr=addr_str)
                        candidate.user_id = user["id"]
                        candidate.session_id = sess["id"]
                        candidate.aes_key = pending_aes_key
                        candidate.is_admin = role in {"admin", "moderator"}
                        candidate.admin_role = role if role in {"admin", "moderator"} else None
                        try:
                            hub.add_client(candidate)
                        except ValueError as exc:
                            _send_raw_error(conn, addr_str, str(exc))
                            return
                        client = candidate
                        netstats.add_in(client, len(data), count_msg=True)
                        client.send({"type": "ready", "user": user})
                        continue

                    _send_raw_error(
                        conn,
                        addr_str,
                        'First message must be "key", "login", or "auth".',
                    )
                    return

                netstats.add_in(client, 0, count_msg=True)
                hub.handle_message(client, msg)

    except OSError:
        # Network resets/broken pipes are cleaned up in finally
        pass
    finally:
        if client is not None:
            hub.remove_client(client)
            client.close()
        else:
            try:
                # close() releases the OS socket descriptor and sends TCP FIN
                conn.close()
            except OSError:
                pass
            detail = "[LAB probe]" if (not received_any and addr[0] == "127.0.0.1") else ""
            log_event("close", detail=detail, addr=addr_str)


def start_server() -> None:
    """Create the listening TCP socket and spawn a daemon thread per client."""
    init_db()
    load_or_create_server_key()
    hub.start_heartbeat()
    # socket(AF_INET, SOCK_STREAM) creates an IPv4 TCP socket
    server_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    log_event("socket", detail="AF_INET, SOCK_STREAM")

    # setsockopt(SO_REUSEADDR) allows quick rebinding after a server restart
    server_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)

    # bind() attaches the socket to the configured IP address and TCP port
    server_sock.bind((HOST, TCP_PORT))
    log_event("bind", addr=f"{HOST}:{TCP_PORT}")

    # listen(BACKLOG) marks the socket passive with a pending-connection queue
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
                # Never let one bad client stop the accept loop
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

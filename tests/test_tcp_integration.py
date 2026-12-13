"""Integration test for raw TCP server with real sockets."""

import socket
import threading
import time

from app import db, tcp_server
from app.protocol import LineBuffer, build, parse


def _recv_until(sock: socket.socket, buf: LineBuffer, predicate, timeout: float = 3.0):
    deadline = time.monotonic() + timeout
    sock.settimeout(0.5)
    while time.monotonic() < deadline:
        try:
            chunk = sock.recv(4096)
        except socket.timeout:
            continue
        if not chunk:
            break
        for line in buf.feed(chunk):
            msg = parse(line)
            if predicate(msg):
                return msg
    raise AssertionError("Timed out waiting for matching TCP message")


def test_tcp_server_two_clients_bangla_and_coalesced_lines():
    db.init_db()
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)
    port = srv.getsockname()[1]

    stop = threading.Event()

    def accept_loop():
        srv.settimeout(0.2)
        while not stop.is_set():
            try:
                conn, addr = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(
                target=tcp_server.handle, args=(conn, addr), daemon=True
            ).start()

    t = threading.Thread(target=accept_loop, daemon=True)
    t.start()

    c1 = socket.create_connection(("127.0.0.1", port), timeout=3)
    c2 = socket.create_connection(("127.0.0.1", port), timeout=3)
    b1, b2 = LineBuffer(), LineBuffer()

    try:
        c1.sendall(build("join", user="TcpAlpha").encode("utf-8"))
        _recv_until(c1, b1, lambda m: m.get("type") == "users")

        c2.sendall(build("join", user="TcpBeta").encode("utf-8"))
        _recv_until(c2, b2, lambda m: m.get("type") == "users")

        # Send two JSON lines in a single sendall() call, including Bangla text
        coalesced = (
            build("chat", text="প্রথম বার্তা")
            + build("chat", text="দ্বিতীয় বার্তা 👋")
        ).encode("utf-8")
        c1.sendall(coalesced)

        m1 = _recv_until(
            c2, b2, lambda m: m.get("type") == "chat" and m.get("text") == "প্রথম বার্তা"
        )
        m2 = _recv_until(
            c2, b2, lambda m: m.get("type") == "chat" and m.get("text") == "দ্বিতীয় বার্তা 👋"
        )
        assert m1["from"] == "TcpAlpha"
        assert m2["from"] == "TcpAlpha"
    finally:
        stop.set()
        c1.close()
        c2.close()
        srv.close()

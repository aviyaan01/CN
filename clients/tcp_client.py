"""Raw TCP terminal client for NetChat (Phase 1: plain-text UTF-8).

Usage:
    python clients/tcp_client.py [host] [port]
Defaults to 127.0.0.1 and 55555.
"""

import argparse
import socket
import sys
import threading


def _configure_utf8_stdio() -> None:
    """Ensure stdin/stdout use UTF-8 so Bangla and emoji render properly."""
    for stream in (sys.stdin, sys.stdout):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def _receive_loop(sock: socket.socket, stop_event: threading.Event) -> None:
    """Background thread: receive UTF-8 messages from the server and print them."""
    try:
        while not stop_event.is_set():
            # recv(1024) blocks until data arrives or the server closes the connection
            data = sock.recv(1024)
            if not data:
                print("\n[Disconnected from server]", flush=True)
                stop_event.set()
                break
            text = data.decode("utf-8", errors="replace")
            print(f"\n{text}", flush=True)
    except OSError:
        if not stop_event.is_set():
            print("\n[Connection closed]", flush=True)
            stop_event.set()


def run_client(host: str, port: int) -> None:
    """Connect to the TCP chat server and handle send/receive loops."""
    _configure_utf8_stdio()
    stop_event = threading.Event()

    # socket(AF_INET, SOCK_STREAM) creates an IPv4 TCP client socket
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        # connect() performs the 3-way TCP handshake with the server
        sock.connect((host, port))
        print(f"Connected to {host}:{port}", flush=True)

        nickname = input("Enter nickname: ").strip()
        # sendall() transmits the nickname bytes over the TCP stream
        sock.sendall(nickname.encode("utf-8"))

        recv_thread = threading.Thread(
            target=_receive_loop, args=(sock, stop_event), daemon=True
        )
        recv_thread.start()

        print("Type messages and press Enter (Ctrl+C to quit):", flush=True)
        while not stop_event.is_set():
            try:
                line = input()
            except EOFError:
                break

            if stop_event.is_set():
                break
            if not line:
                continue

            # sendall() sends the UTF-8 encoded chat line to the server
            sock.sendall(line.encode("utf-8"))

    except KeyboardInterrupt:
        print("\nLeaving chat...", flush=True)
    except OSError as exc:
        print(f"Network error: {exc}", flush=True)
    finally:
        stop_event.set()
        try:
            # close() sends TCP FIN and releases the client socket
            sock.close()
        except OSError:
            pass


def main() -> None:
    parser = argparse.ArgumentParser(description="NetChat raw TCP client")
    parser.add_argument("host", nargs="?", default="127.0.0.1", help="Server host")
    parser.add_argument("port", nargs="?", type=int, default=55555, help="Server port")
    args = parser.parse_args()
    run_client(args.host, args.port)


if __name__ == "__main__":
    main()

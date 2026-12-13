"""Demo attack script for NetChat (Phase 4).

Connects as an unauthenticated normal TCP user and attempts to send an
admin-only kick command. Demonstrates that the server enforces permissions
on the server side and refuses the request.
"""

import argparse
from pathlib import Path
import socket
import sys

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.protocol import LineBuffer, build, parse


def run_fake_attack(host: str, port: int) -> None:
    """Connect, join as a normal user, attempt kick without auth, print response."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    buf = LineBuffer()
    try:
        sock.connect((host, port))
        print(f"Connected to {host}:{port} as FakeAttacker")

        # Step 1: Join as a normal user
        sock.sendall(build("join", user="FakeAttacker").encode("utf-8"))
        # Read initial join/users messages
        sock.settimeout(1.0)
        try:
            buf.feed(sock.recv(4096))
        except socket.timeout:
            pass

        # Step 2: Send forged admin kick command without authenticating
        forged = build("cmd", name="kick", target="someone")
        print(f"Sending forged command: {forged.strip()}")
        sock.sendall(forged.encode("utf-8"))

        # Step 3: Print the server's rejection response
        sock.settimeout(3.0)
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            for line in buf.feed(chunk):
                msg = parse(line)
                print("Server response:", msg)
                if msg.get("type") == "error":
                    return
    finally:
        sock.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="NetChat fake admin attack test")
    parser.add_argument("host", nargs="?", default="127.0.0.1")
    parser.add_argument("port", nargs="?", type=int, default=55555)
    args = parser.parse_args()
    run_fake_attack(args.host, args.port)


if __name__ == "__main__":
    main()

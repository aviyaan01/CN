"""JSON-protocol TCP terminal client for NetChat (Phase 2).

Usage:
    python clients/tcp_client.py [host] [port]
Defaults to 127.0.0.1 and 55555.
"""

import argparse
from datetime import datetime
import os
from pathlib import Path
import socket
import sys
import threading

# Allow running directly as `python clients/tcp_client.py` from any directory
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.crypto import aes_decrypt, aes_encrypt, rsa_encrypt_key
from app.protocol import LineBuffer, ProtocolError, build, crc32_of, parse


def _configure_utf8_stdio() -> None:
    """Ensure stdin/stdout use UTF-8 so Bangla and emoji render properly."""
    for stream in (sys.stdin, sys.stdout):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def _format_ts(ts: object) -> str:
    """Format a unix timestamp into HH:MM:SS."""
    if isinstance(ts, (int, float)):
        return datetime.fromtimestamp(ts).strftime("%H:%M:%S")
    return datetime.now().strftime("%H:%M:%S")


def _print_message(msg: dict) -> None:
    """Pretty-print an incoming protocol message to the terminal."""
    mtype = msg.get("type")
    ts_str = _format_ts(msg.get("ts"))
    room = msg.get("room", "general")

    if mtype == "chat":
        sender = msg.get("from", "?")
        text = msg.get("text", "")
        prefix = "[history] " if msg.get("history") else ""
        enc_tag = "[ENC] " if msg.get("enc") else ""
        if msg.get("private"):
            to_user = msg.get("to", "?")
            print(f"{prefix}{enc_tag}[{ts_str}] [{room}] (private {sender} -> {to_user}): {text}", flush=True)
        else:
            print(f"{prefix}{enc_tag}[{ts_str}] [{room}] {sender}: {text}", flush=True)
    elif mtype == "join":
        print(f"[{ts_str}] * {msg.get('user')} joined #{room}", flush=True)
    elif mtype == "leave":
        print(f"[{ts_str}] * {msg.get('user')} left #{room}", flush=True)
    elif mtype == "users":
        users = ", ".join(msg.get("users", []))
        print(f"[#{room}] Users ({len(msg.get('users', []))}): {users}", flush=True)
    elif mtype == "error":
        print(f"[ERROR] {msg.get('text', '')}", flush=True)
    elif mtype == "pong":
        print(f"[{ts_str}] [pong]", flush=True)
    else:
        print(f"[{mtype}] {msg}", flush=True)


def _receive_loop(
    sock: socket.socket,
    stop_event: threading.Event,
    send_lock: threading.Lock,
    crypto_state: dict,
) -> None:
    """Background thread: frame incoming JSON lines and print parsed messages."""
    buf = LineBuffer()
    try:
        while not stop_event.is_set():
            # recv(1024) blocks until TCP bytes arrive or the server closes
            data = sock.recv(1024)
            if not data:
                print("\n[Disconnected from server]", flush=True)
                stop_event.set()
                break

            try:
                lines = buf.feed(data)
            except ProtocolError as exc:
                print(f"\n[Protocol error] {exc}", flush=True)
                continue

            for line in lines:
                try:
                    msg = parse(line)
                    mtype = msg.get("type")
                    if mtype == "ping":
                        # Auto-reply to server heartbeat ping without printing
                        pong_wire = build("pong", id=msg.get("id")).encode("utf-8")
                        with send_lock:
                            sock.sendall(pong_wire)
                        continue
                    if mtype == "hello" and isinstance(msg.get("pubkey"), str):
                        aes_key = os.urandom(32)
                        crypto_state["aes_key"] = aes_key
                        enc_key_b64 = rsa_encrypt_key(msg["pubkey"], aes_key)
                        key_wire = build("key", enc_key=enc_key_b64).encode("utf-8")
                        with send_lock:
                            sock.sendall(key_wire)
                        continue
                    if mtype == "key":
                        if msg.get("ok"):
                            print("[encryption] AES-256-GCM key exchanged (/enc on | /enc off)", flush=True)
                        continue
                    if mtype == "chat":
                        if "encryption" in msg:
                            crypto_state["enc_on"] = bool(msg["encryption"])
                        if msg.get("enc") is True and crypto_state["aes_key"] is not None:
                            try:
                                msg["text"] = aes_decrypt(crypto_state["aes_key"], str(msg.get("text", "")))
                            except Exception as exc:
                                msg["text"] = f"<decryption error: {exc}>"
                        if "crc" in msg and msg["crc"] != crc32_of(str(msg.get("text", ""))):
                            print("[WARNING] CRC32 checksum mismatch on received message!", flush=True)
                    _print_message(msg)
                except ProtocolError as exc:
                    print(f"\n[Protocol error] {exc}", flush=True)
    except OSError:
        if not stop_event.is_set():
            print("\n[Connection closed]", flush=True)
            stop_event.set()


def run_client(host: str, port: int) -> None:
    """Connect to the TCP server, join with a nickname, and chat."""
    _configure_utf8_stdio()
    stop_event = threading.Event()
    send_lock = threading.Lock()
    crypto_state: dict = {"aes_key": None, "enc_on": False}

    # socket(AF_INET, SOCK_STREAM) creates an IPv4 TCP client socket
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        # connect() performs the 3-way TCP handshake with the server
        sock.connect((host, port))
        print(f"Connected to {host}:{port}", flush=True)

        nickname = input("Enter nickname: ").strip()
        join_wire = build("join", user=nickname)
        # sendall() transmits the initial JSON join line
        with send_lock:
            sock.sendall(join_wire.encode("utf-8"))

        recv_thread = threading.Thread(
            target=_receive_loop,
            args=(sock, stop_event, send_lock, crypto_state),
            daemon=True,
        )
        recv_thread.start()

        print("Type messages, /enc on|off, /corrupt, or /help (Ctrl+C to quit):", flush=True)
        corrupt_next = False
        while not stop_event.is_set():
            try:
                line = input()
            except EOFError:
                break

            if stop_event.is_set():
                break
            if not line.strip():
                continue

            stripped = line.strip()
            if stripped == "/corrupt":
                corrupt_next = True
                print("[demo] Next message will be sent with a corrupted CRC32 checksum.", flush=True)
                continue

            if stripped in {"/enc on", "/enc off"}:
                mode = stripped.split()[1]
                wire = build("cmd", name="encryption", target=mode)
            else:
                crc_val = crc32_of(line)
                if corrupt_next:
                    crc_val = crc_val ^ 0xFFFFFFFF
                    corrupt_next = False

                if (
                    crypto_state["enc_on"]
                    and crypto_state["aes_key"] is not None
                    and not stripped.startswith("/")
                ):
                    token = aes_encrypt(crypto_state["aes_key"], line)
                    wire = build("chat", text=token, enc=True, crc=crc_val)
                else:
                    wire = build("chat", text=line, crc=crc_val)

            # sendall() sends the JSON chat line over the TCP stream
            with send_lock:
                sock.sendall(wire.encode("utf-8"))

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
    parser = argparse.ArgumentParser(description="NetChat JSON TCP client")
    parser.add_argument("host", nargs="?", default="127.0.0.1", help="Server host")
    parser.add_argument("port", nargs="?", type=int, default=55555, help="Server port")
    args = parser.parse_args()
    run_client(args.host, args.port)


if __name__ == "__main__":
    main()

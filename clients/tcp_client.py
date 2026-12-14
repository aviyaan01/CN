"""JSON-protocol TCP terminal client for NetChat (Phase 2).

Usage:
    python clients/tcp_client.py [host] [port]
Defaults to 127.0.0.1 and 55555.
"""

import argparse
import base64
from datetime import datetime
import getpass
import hashlib
import json
import math
import os
from pathlib import Path
import socket
import sys
import threading
import urllib.error
import urllib.request
import zlib

# Allow running directly as `python clients/tcp_client.py` from any directory
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from app.config import FILE_CHUNK_SIZE, KEYS_DIR
from app.crypto import aes_decrypt, aes_encrypt, rsa_encrypt_key
from app.protocol import LineBuffer, ProtocolError, build, crc32_of, parse

MAX_SKIPPED_KEYS = 100


# --- Layer 2 DM End-to-End Encryption (ECDH P-256 + HKDF-SHA-256 + AES-256-GCM) ---
# Exact same math and wire format as static/js/e2ee.js for browser <-> TCP interop.


def e2ee_generate_keypair() -> ec.EllipticCurvePrivateKey:
    """Generate a new ECDH P-256 identity private key."""
    return ec.generate_private_key(ec.SECP256R1())


def e2ee_public_spki_b64(private_key: ec.EllipticCurvePrivateKey) -> str:
    """Export the public key as SPKI DER base64 (matching WebCrypto exportKey('spki'))."""
    spki = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return base64.b64encode(spki).decode("ascii")


def e2ee_key_id(spki_b64: str) -> str:
    """First 16 lowercase hex chars of SHA-256(spki_der_bytes)."""
    raw = base64.b64decode(spki_b64.strip())
    return hashlib.sha256(raw).hexdigest()[:16]


def e2ee_safety_number(pub_a_b64: str, pub_b_b64: str) -> str:
    """12 groups of 5 decimal digits from SHA-256 of the two sorted SPKI public keys."""
    a = base64.b64decode(pub_a_b64.strip())
    b = base64.b64decode(pub_b_b64.strip())
    first, second = (a, b) if a <= b else (b, a)
    h0 = hashlib.sha256(first + second).digest()
    h1 = hashlib.sha256(h0 + b"\x01").digest()
    buf = h0 + h1
    groups = []
    for i in range(12):
        off = i * 5
        val = int.from_bytes(buf[off : off + 5], "big")
        groups.append(f"{val % 100000:05d}")
    return " ".join(groups)


def e2ee_hkdf(ikm: bytes, salt: bytes, info: str, length: int = 32) -> bytes:
    """Derive key bytes using HKDF-SHA-256 (matches WebCrypto HKDF)."""
    return HKDF(
        algorithm=hashes.SHA256(),
        length=length,
        salt=salt if salt else None,
        info=info.encode("utf-8"),
    ).derive(ikm)


def e2ee_derive_root_and_chains(
    my_private_key: ec.EllipticCurvePrivateKey,
    peer_pub_b64: str,
    user_id_a: int,
    user_id_b: int,
) -> tuple[bytes, bytes, bytes]:
    """Compute (root, chain_a, chain_b) from ECDH shared secret and sorted user IDs."""
    peer_pub = serialization.load_der_public_key(base64.b64decode(peer_pub_b64.strip()))
    assert isinstance(peer_pub, ec.EllipticCurvePublicKey)
    shared = my_private_key.exchange(ec.ECDH(), peer_pub)
    lo, hi = sorted((int(user_id_a), int(user_id_b)))
    root = e2ee_hkdf(shared, f"{lo}:{hi}".encode("utf-8"), "netchat-dm-v1", 32)
    chain_a = e2ee_hkdf(root, b"", f"chain:{user_id_a}", 32)
    chain_b = e2ee_hkdf(root, b"", f"chain:{user_id_b}", 32)
    return root, chain_a, chain_b


def e2ee_kdf_step(chain_key: bytes) -> tuple[bytes, bytes]:
    """One ratchet-lite step: returns (message_key, next_chain_key)."""
    mk = e2ee_hkdf(chain_key, b"", "mk", 32)
    next_ck = e2ee_hkdf(chain_key, b"", "ck", 32)
    return mk, next_ck


def e2ee_build_aad(conv_id: int, sender_id: int, n: int, client_msg_id: str) -> bytes:
    """Build AES-GCM AAD binding ciphertext to conversation, sender, index, and message id."""
    return f"{conv_id}:{sender_id}:{n}:{client_msg_id}".encode("utf-8")


def e2ee_encrypt(
    message_key: bytes, plaintext_str: str, aad: bytes, nonce: bytes | None = None
) -> tuple[bytes, bytes]:
    """Encrypt UTF-8 plaintext with AES-256-GCM + AAD. Returns (nonce, ct_with_tag)."""
    iv = nonce if nonce is not None else os.urandom(12)
    ct = AESGCM(message_key).encrypt(iv, plaintext_str.encode("utf-8"), aad)
    return iv, ct


def e2ee_decrypt(message_key: bytes, nonce: bytes, ct: bytes, aad: bytes) -> str:
    """Decrypt AES-256-GCM ciphertext with AAD back to UTF-8 string."""
    pt = AESGCM(message_key).decrypt(nonce, ct, aad)
    return pt.decode("utf-8")


def e2ee_load_or_create_key(
    username: str, password: str, keys_dir: Path | None = None
) -> ec.EllipticCurvePrivateKey:
    """Load or create keys/client_<username>.pem encrypted with the user's password."""
    root = keys_dir if keys_dir is not None else (PROJECT_ROOT / KEYS_DIR)
    root.mkdir(parents=True, exist_ok=True)
    safe_u = "".join(ch for ch in username if ch.isalnum() or ch in "._-") or "user"
    key_path = root / f"client_{safe_u}.pem"
    pw_bytes = password.encode("utf-8")
    if key_path.is_file():
        return serialization.load_pem_private_key(key_path.read_bytes(), password=pw_bytes)
    priv = e2ee_generate_keypair()
    pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.BestAvailableEncryption(pw_bytes),
    )
    key_path.write_bytes(pem)
    return priv


class DmRatchetSession:
    """Per-DM ratchet-lite state with out-of-order skipped key cache (max 100)."""

    def __init__(
        self,
        my_priv: ec.EllipticCurvePrivateKey,
        my_user_id: int,
        peer_pub_b64: str,
        peer_user_id: int,
        conv_id: int,
    ) -> None:
        self.my_user_id = int(my_user_id)
        self.peer_user_id = int(peer_user_id)
        self.conv_id = int(conv_id)
        self.my_key_id = e2ee_key_id(e2ee_public_spki_b64(my_priv))
        _root, send_ck, recv_ck = e2ee_derive_root_and_chains(
            my_priv, peer_pub_b64, self.my_user_id, self.peer_user_id
        )
        self.send_ck = send_ck
        self.send_n = 0
        self.recv_ck = recv_ck
        self.recv_n = 0
        self.skipped: dict[int, bytes] = {}

    def encrypt_envelope(
        self, client_msg_id: str, text: str, reply_preview: dict | None = None, nonce: bytes | None = None
    ) -> dict:
        n = self.send_n
        mk, next_ck = e2ee_kdf_step(self.send_ck)
        aad = e2ee_build_aad(self.conv_id, self.my_user_id, n, client_msg_id)
        inner = json.dumps({"text": text, "reply_preview": reply_preview}, ensure_ascii=False)
        iv, ct = e2ee_encrypt(mk, inner, aad, nonce=nonce)
        self.send_ck = next_ck
        self.send_n = n + 1
        return {
            "e2ee": "v1",
            "n": n,
            "nonce": base64.b64encode(iv).decode("ascii"),
            "ct": base64.b64encode(ct).decode("ascii"),
            "sender_key_id": self.my_key_id,
        }

    def decrypt_envelope(self, sender_id: int, client_msg_id: str, envelope: dict) -> dict:
        n = int(envelope["n"])
        if n < self.recv_n:
            mk = self.skipped.pop(n, None)
            if mk is None:
                raise ValueError("Skipped message key missing or already consumed")
        else:
            if n - self.recv_n > MAX_SKIPPED_KEYS:
                raise ValueError("Too many skipped messages (>100); reset session required")
            while self.recv_n < n:
                smk, self.recv_ck = e2ee_kdf_step(self.recv_ck)
                self.skipped[self.recv_n] = smk
                self.recv_n += 1
            mk, self.recv_ck = e2ee_kdf_step(self.recv_ck)
            self.recv_n += 1

        aad = e2ee_build_aad(self.conv_id, sender_id, n, client_msg_id)
        iv = base64.b64decode(envelope["nonce"])
        ct = base64.b64decode(envelope["ct"])
        plain_json = e2ee_decrypt(mk, iv, ct, aad)
        return json.loads(plain_json)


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

    if mtype == "msg_new":
        sender = msg.get("sender_username", "?")
        cid = msg.get("conversation_id", "?")
        text = msg.get("text", "")
        print(f"[{ts_str}] [conv:{cid}] {sender}: {text}", flush=True)
    elif mtype == "msg_ack":
        print(f"[{ts_str}] [ack id={msg.get('id')} status={msg.get('status')}]", flush=True)
    elif mtype == "receipt":
        print(f"[{ts_str}] [receipt conv={msg.get('conversation_id')} {msg.get('status')} by user:{msg.get('user_id')}]", flush=True)
    elif mtype == "presence":
        st = "online" if msg.get("online") else "offline"
        print(f"[{ts_str}] [presence user:{msg.get('user_id')} -> {st}]", flush=True)
    elif mtype == "chat":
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
    ack_state: dict,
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
                            crypto_state["key_ready"].set()
                            print("[encryption] AES-256-GCM key exchanged (/enc on | /enc off)", flush=True)
                        continue
                    if mtype == "ready":
                        u = msg.get("user") or {}
                        crypto_state["user"] = u
                        if msg.get("token"):
                            crypto_state["token"] = msg["token"]
                        crypto_state["logged_in"].set()
                        print(f"[Logged in as @{u.get('username', '?')} ({u.get('display_name', '')})]", flush=True)
                        continue
                    if mtype == "file_ack":
                        ack_state["seq"] = msg.get("seq")
                        ack_state["ok"] = bool(msg.get("ok"))
                        ack_state["event"].set()
                        continue
                    if mtype == "msg_new":
                        if msg.get("e2ee") and isinstance(msg.get("envelope"), dict):
                            dec_fn = crypto_state.get("decrypt_dm")
                            if callable(dec_fn):
                                try:
                                    msg["text"] = f"🔒 {dec_fn(msg)}"
                                except Exception as exc:
                                    msg["text"] = f"🔒 <cannot decrypt: {exc}>"
                            else:
                                msg["text"] = "🔒 <encrypted>"
                        _print_message(msg)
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
                    if mtype == "cmd" and msg.get("name") == "typing":
                        print(f"[#{msg.get('target', 'general')}] {msg.get('user', '?')} is typing...", flush=True)
                        continue
                    _print_message(msg)
                except ProtocolError as exc:
                    print(f"\n[Protocol error] {exc}", flush=True)
    except OSError:
        if not stop_event.is_set():
            print("\n[Connection closed]", flush=True)
            stop_event.set()


def _send_file(
    sock: socket.socket,
    send_lock: threading.Lock,
    ack_state: dict,
    file_path_str: str,
    corrupt_chunk: int | None,
) -> None:
    """Send a local file in CRC32-checked chunks with ACK + retry and SHA-256."""
    path = Path(file_path_str.strip().strip('"').strip("'"))
    if not path.is_file():
        print(f"[file] Not found: {path}", flush=True)
        return

    file_size = path.stat().st_size
    chunk_size = FILE_CHUNK_SIZE
    total_chunks = max(1, math.ceil(file_size / chunk_size))
    retries = 0
    corrupt_once = corrupt_chunk

    hasher = hashlib.sha256()
    with open(path, "rb") as f:
        while block := f.read(65536):
            hasher.update(block)
    sha256_hex = hasher.hexdigest()

    ack_state["event"].clear()
    start_wire = build(
        "file_start", name=path.name, size=file_size, chunk_size=chunk_size
    ).encode("utf-8")
    with send_lock:
        sock.sendall(start_wire)

    if not ack_state["event"].wait(timeout=2.0) or not ack_state["ok"]:
        print("[file] Server rejected file_start", flush=True)
        return

    with open(path, "rb") as f:
        for seq in range(total_chunks):
            raw_chunk = f.read(chunk_size)
            real_crc = zlib.crc32(raw_chunk) & 0xFFFFFFFF
            data_b64 = base64.b64encode(raw_chunk).decode("ascii")

            sent_ok = False
            for attempt in range(4):
                send_crc = real_crc
                if corrupt_once is not None and seq == corrupt_once:
                    send_crc = real_crc ^ 0xFFFFFFFF
                    corrupt_once = None

                ack_state["event"].clear()
                chunk_wire = build(
                    "file_chunk", seq=seq, data=data_b64, crc=send_crc
                ).encode("utf-8")
                with send_lock:
                    sock.sendall(chunk_wire)

                if (
                    ack_state["event"].wait(timeout=2.0)
                    and ack_state["seq"] == seq
                    and ack_state["ok"]
                ):
                    sent_ok = True
                    break
                retries += 1

            print(f"chunk {seq + 1}/{total_chunks}, retries {retries}", flush=True)
            if not sent_ok:
                print(f"[file] Failed at chunk {seq} after 3 retries", flush=True)
                return

    end_wire = build("file_end", sha256=sha256_hex).encode("utf-8")
    with send_lock:
        sock.sendall(end_wire)
    print(f"[file] Sent {path.name} ({file_size} bytes, retries={retries})", flush=True)


def _http_register(host: str, web_port: int) -> str | None:
    """Register a new user via REST API and return the session token."""
    username = input("New username (3-20 chars): ").strip()
    full_name = input("Full name: ").strip()
    display_name = input("Display name (optional): ").strip() or full_name
    password = getpass.getpass("Password (8-72 chars): ")
    payload = json.dumps(
        {
            "username": username,
            "full_name": full_name,
            "display_name": display_name,
            "password": password,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        f"http://{host}:{web_port}/api/auth/register",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            print(f"[Registered @{data['user']['username']}]", flush=True)
            return data.get("token")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        print(f"[Register failed] {body}", flush=True)
        return None
    except Exception as exc:
        print(f"[Register failed] {exc}", flush=True)
        return None


def run_client(host: str, port: int, corrupt_chunk: int | None = None, web_port: int = 8000) -> None:
    """Connect to the TCP server, perform key exchange + login/register, and chat."""
    _configure_utf8_stdio()
    stop_event = threading.Event()
    send_lock = threading.Lock()
    crypto_state: dict = {
        "aes_key": None,
        "enc_on": False,
        "key_ready": threading.Event(),
        "logged_in": threading.Event(),
    }
    ack_state: dict = {"seq": None, "ok": False, "event": threading.Event()}

    # socket(AF_INET, SOCK_STREAM) creates an IPv4 TCP client socket
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        # connect() performs the 3-way TCP handshake with the server
        sock.connect((host, port))
        print(f"Connected to {host}:{port}", flush=True)

        recv_thread = threading.Thread(
            target=_receive_loop,
            args=(sock, stop_event, send_lock, crypto_state, ack_state),
            daemon=True,
        )
        recv_thread.start()

        if not crypto_state["key_ready"].wait(timeout=3.0):
            print("[WARNING] Connection is NOT encrypted (RSA+AES handshake unavailable)!", flush=True)

        choice = input("Press Enter or type /login to sign in, or /register to create account: ").strip().lower()
        if choice == "/register":
            token = _http_register(host, web_port)
            if not token:
                return
            crypto_state["token"] = token
            auth_wire = build("auth", token=token)
            with send_lock:
                sock.sendall(auth_wire.encode("utf-8"))
        else:
            username = input("Username: ").strip()
            password = getpass.getpass("Password: ")
            if crypto_state["aes_key"] is not None:
                enc_pw = aes_encrypt(crypto_state["aes_key"], password)
                login_wire = build("login", username=username, password=enc_pw, enc=True)
            else:
                print("[WARNING] Sending password without AES encryption!", flush=True)
                login_wire = build("login", username=username, password=password, enc=False)
            with send_lock:
                sock.sendall(login_wire.encode("utf-8"))

        if not crypto_state["logged_in"].wait(timeout=5.0):
            print("[Authentication failed or timed out]", flush=True)
            return

        def _api_req(path: str, method: str = "GET", payload: dict | None = None):
            tok = crypto_state.get("token")
            if not tok:
                return None
            data = json.dumps(payload).encode("utf-8") if payload is not None else None
            headers = {"Authorization": f"Bearer {tok}"}
            if data is not None:
                headers["Content-Type"] = "application/json"
            req = urllib.request.Request(f"http://{host}:{web_port}{path}", data=data, headers=headers, method=method)
            with urllib.request.urlopen(req, timeout=10) as resp:
                return json.loads(resp.read().decode("utf-8"))

        active_conv_id = 1
        try:
            convs = _api_req("/api/conversations") or []
            if convs:
                active_conv_id = int(convs[0]["id"])
        except Exception:
            pass

        print("Commands: /dm <username> <text>, /groups, /read, /enc on|off, /sendfile <path>, /corrupt (Ctrl+C to quit):", flush=True)
        # Phase B: auto-load/generate P-256 E2EE key and upload public key
        e2ee_priv = None
        e2ee_sessions: dict[tuple[int, int], DmRatchetSession] = {}
        my_user = crypto_state.get("user") or {}
        if my_user.get("id") and crypto_state.get("token"):
            try:
                e2ee_priv = e2ee_load_or_create_key(username, password)
                pub_b64 = e2ee_public_spki_b64(e2ee_priv)
                _api_req("/api/keys", method="PUT", payload={"public_key": pub_b64, "device_id": "tcp"})
                print(f"[E2EE] Identity key ready (key_id={e2ee_key_id(pub_b64)})", flush=True)
            except Exception as exc:
                print(f"[E2EE] Key setup warning: {exc}", flush=True)

        def _get_dm_session(conv_id: int, peer_id: int) -> DmRatchetSession:
            key = (conv_id, peer_id)
            if key in e2ee_sessions:
                return e2ee_sessions[key]
            assert e2ee_priv is not None
            peer_key = _api_req(f"/api/keys/{peer_id}")
            if not peer_key or not peer_key.get("public_key"):
                raise RuntimeError("Peer has no E2EE public key")
            sess = DmRatchetSession(
                e2ee_priv, int(my_user["id"]), peer_key["public_key"], peer_id, conv_id
            )
            e2ee_sessions[key] = sess
            return sess

        def _decrypt_incoming_dm(msg: dict) -> str:
            if e2ee_priv is None or not my_user.get("id"):
                raise RuntimeError("No local E2EE key")
            sender_id = int(msg["sender_id"])
            if sender_id == int(my_user["id"]):
                return "(sent from this account)"
            sess = _get_dm_session(int(msg["conversation_id"]), sender_id)
            parsed = sess.decrypt_envelope(sender_id, str(msg["client_msg_id"]), msg["envelope"])
            return str(parsed.get("text", ""))

        crypto_state["decrypt_dm"] = _decrypt_incoming_dm

        corrupt_next = False
        msg_seq = 0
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
            if stripped == "/groups":
                try:
                    convs = _api_req("/api/conversations") or []
                    for cv in convs:
                        title = cv.get("name") or (cv.get("other_user") or {}).get("username") or f"conv:{cv['id']}"
                        print(f"  [{cv['id']}] {title} (unread={cv.get('unread_count', 0)})", flush=True)
                except Exception as exc:
                    print(f"[groups error] {exc}", flush=True)
                continue
            if stripped == "/read":
                try:
                    msgs = _api_req(f"/api/conversations/{active_conv_id}/messages?limit=1") or []
                    if msgs:
                        wire = build("receipt", conversation_id=active_conv_id, status="read", up_to_id=int(msgs[0]["id"]))
                        with send_lock:
                            sock.sendall(wire.encode("utf-8"))
                except Exception as exc:
                    print(f"[read error] {exc}", flush=True)
                continue
            if stripped.startswith("/dm "):
                parts = stripped.split(None, 2)
                if len(parts) < 3:
                    print("Usage: /dm <username> <text>", flush=True)
                    continue
                target_u, dm_text = parts[1], parts[2]
                try:
                    found = _api_req(f"/api/users/search?q={target_u}") or []
                    match = next((u for u in found if u["username"].lower() == target_u.lower()), None)
                    if not match:
                        print(f"User @{target_u} not found.", flush=True)
                        continue
                    dm = _api_req("/api/conversations/dm", method="POST", payload={"user_id": match["id"]})
                    msg_seq += 1
                    cmid = f"tcp-{os.getpid()}-{msg_seq}"
                    dm_id = int(dm["id"])
                    if e2ee_priv is not None:
                        try:
                            sess = _get_dm_session(dm_id, int(match["id"]))
                            env = sess.encrypt_envelope(cmid, dm_text)
                            wire = build(
                                "msg_send",
                                conversation_id=dm_id,
                                client_msg_id=cmid,
                                envelope=env,
                                crc=crc32_of(env["ct"]),
                            )
                        except Exception as e2ee_exc:
                            print(f"[E2EE] Fallback/error: {e2ee_exc}", flush=True)
                            wire = build("msg_send", conversation_id=dm_id, client_msg_id=cmid, text=dm_text, crc=crc32_of(dm_text))
                    else:
                        wire = build("msg_send", conversation_id=dm_id, client_msg_id=cmid, text=dm_text, crc=crc32_of(dm_text))
                    with send_lock:
                        sock.sendall(wire.encode("utf-8"))
                except Exception as exc:
                    print(f"[dm error] {exc}", flush=True)
                continue
            if stripped == "/typing":
                wire = build("typing", conversation_id=active_conv_id, on=True)
                with send_lock:
                    sock.sendall(wire.encode("utf-8"))
                continue
            if stripped.startswith("/sendfile "):
                _send_file(sock, send_lock, ack_state, stripped[10:], corrupt_chunk)
                continue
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

                msg_seq += 1
                cmid = f"tcp-{os.getpid()}-{msg_seq}"
                if (
                    crypto_state["enc_on"]
                    and crypto_state["aes_key"] is not None
                    and not stripped.startswith("/")
                ):
                    token = aes_encrypt(crypto_state["aes_key"], line)
                    wire = build("msg_send", conversation_id=active_conv_id, client_msg_id=cmid, text=token, enc=True, crc=crc_val)
                else:
                    wire = build("msg_send", conversation_id=active_conv_id, client_msg_id=cmid, text=line, crc=crc_val)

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
    parser.add_argument(
        "--corrupt-chunk",
        type=int,
        default=None,
        help="Demo flag: corrupt CRC on chunk N once to demonstrate retry",
    )
    args = parser.parse_args()
    run_client(args.host, args.port, corrupt_chunk=args.corrupt_chunk)


if __name__ == "__main__":
    main()

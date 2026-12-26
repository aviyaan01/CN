"""Shared ChatHub for NetChat (Phase 2).

Manages rooms, users, broadcasts, private messages, and slash commands
independently of transport (TCP or WebSocket) using a threading.Lock.
"""

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hmac
import json
import re
import threading
import time
from typing import Any, Callable

from app.config import (
    ADMIN_PASSWORD,
    CALL_RING_TIMEOUT_SECONDS,
    HEARTBEAT_INTERVAL,
    HEARTBEAT_TIMEOUT,
    MAX_MESSAGE_LENGTH,
    MOD_PASSWORD,
)
from app import db, netstats
from app.crypto import aes_decrypt, aes_encrypt, get_public_pem, rsa_decrypt_key
from app.events import log_app
from app.filetransfer import file_manager
from app.protocol import crc32_of
from app.ratelimit import TokenBucket

DEFAULT_ROOM = "general"


def _is_valid_name(name: str) -> bool:
    """Return True if a nickname or room name is 1-20 chars with no whitespace."""
    return 1 <= len(name) <= 20 and not any(ch.isspace() for ch in name)


@dataclass
class Client:
    """Transport-agnostic representation of a connected chat user."""

    nickname: str
    kind: str  # "tcp" or "web"
    addr: str
    send: Callable[[dict[str, Any]], None]
    close: Callable[[], None] = lambda: None
    room: str = DEFAULT_ROOM
    is_admin: bool = False
    admin_role: str | None = None
    user_id: int | None = None
    session_id: int | None = None
    device_id: int | None = None
    aes_key: bytes | None = None
    encryption_on: bool = False
    protocol: str = "v1"
    bucket: TokenBucket = field(default_factory=TokenBucket)
    last_rate_warn: float = 0.0


class ChatHub:
    """Thread-safe central chat state shared by TCP and WebSocket clients."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._clients: dict[str, Client] = {}
        self._all_clients: dict[int, Client] = {}
        self._user_clients: dict[int, list[Client]] = {}
        self._rooms: dict[str, set[str]] = {DEFAULT_ROOM: set()}
        self._pending_pings: dict[tuple[int, int], float] = {}
        self._typing_last: dict[tuple[int, int], float] = {}
        self._active_calls: dict[int, dict[str, Any]] = {}
        self._ping_seq = 0
        self._heartbeat_started = False
        self._admin_subs_lock = threading.Lock()
        self._admin_subs: list[Callable[[dict[str, Any]], None]] = []

    def subscribe_admin(self, cb: Callable[[dict[str, Any]], None]) -> None:
        """Register a listener for live /ws/admin events."""
        with self._admin_subs_lock:
            if cb not in self._admin_subs:
                self._admin_subs.append(cb)

    def unsubscribe_admin(self, cb: Callable[[dict[str, Any]], None]) -> None:
        """Remove a /ws/admin event listener."""
        with self._admin_subs_lock:
            if cb in self._admin_subs:
                self._admin_subs.remove(cb)

    def emit_admin_event(self, event_type: str, **data: Any) -> None:
        """Push a timestamped event to all /ws/admin subscribers."""
        ev = {"type": event_type, "ts": int(time.time()), **data}
        with self._admin_subs_lock:
            cbs = list(self._admin_subs)
        for cb in cbs:
            try:
                cb(ev)
            except Exception:
                pass

    def _send_safe(self, client: Client, message_dict: dict[str, Any]) -> None:
        """Send a message to one client, adding CRC32 and encrypting if enabled."""
        try:
            out = message_dict
            if (
                message_dict.get("type") == "chat"
                and "text" in message_dict
                and not message_dict.get("enc")
            ):
                out = dict(message_dict)
                out.setdefault("crc", crc32_of(str(out["text"])))
                if client.encryption_on and client.aes_key is not None:
                    out["text"] = aes_encrypt(client.aes_key, str(out["text"]))
                    out["enc"] = True
            client.send(out)
        except Exception:
            pass

    def _send_pinned_announcements(self, client: Client, room: str) -> None:
        """Deliver active pinned announcements for `room` and 'all' to `client`."""
        for ann in db.list_announcements(room=room, pinned_only=True):
            self._send_safe(
                client,
                {
                    "type": "chat",
                    "id": ann["id"],
                    "from": "server",
                    "room": ann["room"],
                    "text": ann["text"],
                    "announcement": True,
                    "pinned": True,
                    "ts": ann["ts"],
                },
            )

    def _apply_word_filter(self, client: Client, text: str) -> tuple[bool, str]:
        """Check `text` against word_filter rules. Returns (allowed, filtered_text)."""
        rules = db.list_word_filter()
        if not rules:
            return True, text

        filtered = text
        flagged = False
        for rule in rules:
            word = rule["word"]
            if not word:
                continue
            pat = re.compile(
                rf'(?<![^\s.,!?;:\'"()\[\]{{}}<>/\\-]){re.escape(word)}(?![^\s.,!?;:\'"()\[\]{{}}<>/\\-])',
                re.IGNORECASE | re.UNICODE,
            )
            if pat.search(filtered):
                flagged = True
                if rule["action"] == "block":
                    log_app("WARNING", f"Message blocked by word filter from {client.nickname}")
                    self.emit_admin_event(
                        "message_flagged",
                        nickname=client.nickname,
                        word=word,
                        action="block",
                    )
                    self._send_safe(
                        client,
                        {"type": "error", "text": "Message blocked by word filter."},
                    )
                    return False, ""
                filtered = pat.sub(lambda m: "*" * len(m.group(0)), filtered)

        if flagged:
            self.emit_admin_event("message_flagged", nickname=client.nickname, action="mask")
        return True, filtered

    def _send_room_history(self, client: Client, room: str) -> None:
        """Send up to the last 50 persisted messages of `room` to `client` only."""
        for row in db.get_history(room, limit=50):
            self._send_safe(
                client,
                {
                    "type": "chat",
                    "id": row["id"],
                    "from": row["sender"],
                    "room": row["room"],
                    "text": row["text"],
                    "ts": row["ts"],
                    "history": True,
                },
            )

    def _room_targets(self, room: str, exclude: Client | None = None) -> list[Client]:
        """Return a snapshot list of clients in a room (caller must hold _lock)."""
        return [
            c
            for c in self._all_clients.values()
            if c.room == room and c is not exclude
        ]

    def add_client(self, client: Client) -> None:
        """Validate and register a client in its initial room, then announce."""
        if not _is_valid_name(client.nickname):
            raise ValueError("Nickname must be 1-20 characters with no spaces.")
        settings = db.get_runtime_settings()
        if settings["maintenance_mode"] and not client.is_admin:
            raise ValueError("Server is in maintenance mode. Please try again later.")
        ban = db.get_ban(client.nickname)
        if ban is not None:
            if ban["expires_at"] is not None:
                until_str = datetime.fromtimestamp(ban["expires_at"], tz=timezone.utc).strftime(
                    "%Y-%m-%d %H:%M UTC"
                )
            else:
                until_str = "permanent"
            reason = ban["reason"] or "No reason given"
            raise ValueError(f"Nickname '{client.nickname}' is banned ({reason}; until {until_str}).")

        target_room = client.room or DEFAULT_ROOM
        meta = db.ensure_room_meta(target_room, client.nickname)

        with self._lock:
            if client.user_id is None and client.nickname in self._clients:
                raise ValueError(f"Nickname '{client.nickname}' is already taken.")
            if meta["locked"] and not client.is_admin:
                raise ValueError(f"Room #{target_room} is locked.")
            current_members = self._rooms.get(target_room, set())
            if (
                meta["max_users"] > 0
                and client.nickname not in current_members
                and len(current_members) >= meta["max_users"]
                and not client.is_admin
            ):
                raise ValueError(f"Room #{target_room} is full.")
            client.room = target_room
            self._all_clients[id(client)] = client
            self._clients[client.nickname] = client
            if client.user_id is not None:
                self._user_clients.setdefault(client.user_id, []).append(client)
            self._rooms.setdefault(client.room, set()).add(client.nickname)
            room = client.room
            users_list = sorted(self._rooms[room])
            targets = self._room_targets(room)

        netstats.register(client)
        log_app("INFO", f"{client.nickname} ({client.kind}) joined #{room} from {client.addr}")

        now = int(time.time())
        join_msg = {"type": "join", "user": client.nickname, "room": room, "ts": now}
        users_msg = {"type": "users", "room": room, "users": users_list}
        for target in targets:
            self._send_safe(target, join_msg)
            self._send_safe(target, users_msg)
        self._send_safe(client, {"type": "hello", "pubkey": get_public_pem()})
        self._send_safe(client, {"type": "cmd", "name": "room_updated", "room": room, "meta": meta})
        self._send_pinned_announcements(client, room)
        self._send_room_history(client, room)
        welcome_msg = str(settings.get("welcome_message") or "").strip()
        if welcome_msg:
            self._send_safe(
                client,
                {
                    "type": "chat",
                    "user": "system",
                    "room": room,
                    "text": welcome_msg,
                    "ts": now,
                    "system": True,
                },
            )
        mute = db.get_mute(client.nickname)
        if mute is not None:
            self._send_safe(
                client,
                {
                    "type": "cmd",
                    "name": "muted",
                    "until_ts": mute["until_ts"],
                    "reason": mute["reason"],
                },
            )
        self.emit_admin_event("user_joined", nickname=client.nickname, kind=client.kind, room=room, addr=client.addr)
        if client.user_id is not None:
            with self._lock:
                session_count = len(self._user_clients.get(client.user_id, []))
            if session_count == 1:
                self._broadcast_presence(client.user_id, True, None)
            self.deliver_offline_messages(client)

    def remove_client(self, client: Client, reason: str = "disconnected") -> None:
        """Unregister a client and notify remaining room members."""
        removed = False
        room = client.room
        users_list: list[str] = []
        targets: list[Client] = []

        with self._lock:
            cid = id(client)
            if cid in self._all_clients:
                del self._all_clients[cid]
                removed = True
                still_in_room = any(
                    c.nickname == client.nickname and c.room == room
                    for c in self._all_clients.values()
                )
                still_anywhere = [
                    c for c in self._all_clients.values() if c.nickname == client.nickname
                ]
                if client.user_id is not None and client.user_id in self._user_clients:
                    self._user_clients[client.user_id] = [
                        c for c in self._user_clients[client.user_id] if id(c) != cid
                    ]
                    if not self._user_clients[client.user_id]:
                        del self._user_clients[client.user_id]
                if still_anywhere:
                    self._clients[client.nickname] = still_anywhere[0]
                else:
                    self._clients.pop(client.nickname, None)
                if not still_in_room:
                    room_members = self._rooms.get(room)
                    if room_members is not None:
                        room_members.discard(client.nickname)
                        if not room_members and room != DEFAULT_ROOM:
                            del self._rooms[room]
                users_list = sorted(self._rooms.get(room, set()))
                targets = self._room_targets(room)
                for key in [k for k in self._pending_pings if k[0] == cid]:
                    del self._pending_pings[key]

        if not removed:
            return

        if client.user_id is not None:
            with self._lock:
                still_online = client.user_id in self._user_clients
            if not still_online:
                self._handle_call_user_disconnected(client.user_id)
                db.touch_user_last_seen(client.user_id)
                self._broadcast_presence(client.user_id, False, int(time.time()))

        netstats.unregister(client)
        file_manager.cleanup_client(client)
        log_app("INFO", f"{client.nickname} left #{room} ({reason})")
        self.emit_admin_event("user_left", nickname=client.nickname, room=room, reason=reason)

        now = int(time.time())
        leave_msg = {"type": "leave", "user": client.nickname, "room": room, "ts": now}
        users_msg = {"type": "users", "room": room, "users": users_list}
        for target in targets:
            self._send_safe(target, leave_msg)
            self._send_safe(target, users_msg)

    def broadcast(
        self, room: str, message_dict: dict[str, Any], exclude: Client | None = None
    ) -> None:
        """Send a message dictionary to every client in the given room."""
        with self._lock:
            targets = self._room_targets(room, exclude=exclude)
        for target in targets:
            self._send_safe(target, message_dict)

    def send_private(self, sender: Client, target_nick: str, text: str) -> None:
        """Deliver a private chat message only to the sender and target user."""
        with self._lock:
            target = self._clients.get(target_nick)
            room = sender.room

        if target is None:
            self._send_safe(
                sender, {"type": "error", "text": f"User '{target_nick}' not found."}
            )
            return

        msg = {
            "type": "chat",
            "from": sender.nickname,
            "to": target_nick,
            "room": room,
            "text": text,
            "private": True,
            "ts": int(time.time()),
        }
        allowed, filtered = self._apply_word_filter(sender, text)
        if not allowed:
            return
        msg["text"] = filtered
        self._send_safe(target, msg)
        if target is not sender:
            self._send_safe(sender, msg)

    def join_room(self, client: Client, new_room: str) -> None:
        """Move a client from their current room to new_room and update user lists."""
        if not _is_valid_name(new_room):
            self._send_safe(
                client,
                {
                    "type": "error",
                    "text": "Room name must be 1-20 characters with no spaces.",
                },
            )
            return

        meta = db.ensure_room_meta(new_room, client.nickname)
        with self._lock:
            old_room = client.room
            if old_room == new_room:
                return
            if meta["locked"] and not client.is_admin:
                self._send_safe(client, {"type": "error", "text": f"Room #{new_room} is locked."})
                return
            new_members = self._rooms.get(new_room, set())
            if meta["max_users"] > 0 and len(new_members) >= meta["max_users"] and not client.is_admin:
                self._send_safe(client, {"type": "error", "text": f"Room #{new_room} is full."})
                return

            old_members = self._rooms.get(old_room)
            if old_members is not None:
                old_members.discard(client.nickname)
                if not old_members and old_room != DEFAULT_ROOM:
                    del self._rooms[old_room]

            client.room = new_room
            self._rooms.setdefault(new_room, set()).add(client.nickname)

            old_users = sorted(self._rooms.get(old_room, set()))
            old_targets = self._room_targets(old_room)
            new_users = sorted(self._rooms[new_room])
            new_targets = self._room_targets(new_room)

        now = int(time.time())
        leave_msg = {
            "type": "leave",
            "user": client.nickname,
            "room": old_room,
            "ts": now,
        }
        old_users_msg = {"type": "users", "room": old_room, "users": old_users}
        for target in old_targets:
            self._send_safe(target, leave_msg)
            self._send_safe(target, old_users_msg)

        join_msg = {
            "type": "join",
            "user": client.nickname,
            "room": new_room,
            "ts": now,
        }
        new_users_msg = {"type": "users", "room": new_room, "users": new_users}
        for target in new_targets:
            self._send_safe(target, join_msg)
            self._send_safe(target, new_users_msg)
        self._send_safe(client, {"type": "cmd", "name": "room_updated", "room": new_room, "meta": meta})
        self._send_pinned_announcements(client, new_room)
        self._send_room_history(client, new_room)

    def list_users(self, room: str | None = None) -> list[str]:
        """Return sorted nicknames in a room, or across all rooms if room is None."""
        with self._lock:
            if room is None:
                return sorted(self._clients.keys())
            return sorted(self._rooms.get(room, set()))

    def list_rooms(self) -> list[str]:
        """Return sorted names of all active rooms."""
        with self._lock:
            return sorted(self._rooms.keys())

    def handle_message(self, client: Client, message_dict: dict[str, Any]) -> None:
        """Route a parsed protocol message from a client."""
        netstats.touch(client)
        msg_type = message_dict.get("type")

        if msg_type == "ping":
            self._send_safe(client, {"type": "pong", "id": message_dict.get("id"), "ts": int(time.time())})
            return

        if msg_type == "pong":
            ping_id = message_dict.get("id")
            if isinstance(ping_id, int):
                with self._lock:
                    sent_at = self._pending_pings.pop((id(client), ping_id), None)
                if sent_at is not None:
                    rtt_ms = (time.monotonic() - sent_at) * 1000.0
                    netstats.set_latency(client, rtt_ms)
            return

        if msg_type in {"msg_send", "message:send"}:
            self._handle_msg_send(client, message_dict)
            return

        if msg_type in {"msg_edit", "message:edit"}:
            self._handle_msg_edit(client, message_dict)
            return

        if msg_type in {"msg_delete", "message:delete", "message:unsend"}:
            self._handle_msg_delete(client, message_dict)
            return

        if msg_type in {"msg_react", "reaction:toggle"}:
            self._handle_msg_react(client, message_dict)
            return

        if msg_type in {"receipt", "message:read"}:
            self._handle_receipt(client, message_dict)
            return

        if msg_type == "message:delivered":
            self._handle_message_delivered(client, message_dict)
            return

        if msg_type in {"typing", "typing:start", "typing:stop"}:
            self._handle_typing(client, message_dict)
            return

        if msg_type == "message:pin":
            self._handle_message_pin(client, message_dict)
            return

        if msg_type in {"vanish:clear", "ephemeral:screenshot"}:
            self._handle_ephemeral_event(client, message_dict)
            return

        if msg_type in {
            "call:invite",
            "call:accept",
            "call:reject",
            "call:end",
            "call:sdp",
            "call:ice",
            "call:media_state",
        }:
            self._handle_call_event(client, message_dict)
            return

        if msg_type == "key":
            try:
                aes_key = rsa_decrypt_key(str(message_dict.get("enc_key", "")))
            except Exception as exc:
                log_app("WARN", f"RSA key exchange failed for {client.nickname}: {exc}")
                self._send_safe(client, {"type": "error", "text": "Key exchange failed."})
                return
            with self._lock:
                client.aes_key = aes_key
            self._send_safe(client, {"type": "key", "ok": True})
            return

        if msg_type == "chat":
            settings = db.get_runtime_settings()
            raw_text = str(message_dict.get("text", ""))
            if settings["require_encryption"] and message_dict.get("enc") is not True and not client.is_admin:
                self._send_safe(
                    client,
                    {"type": "error", "text": "Encryption is required by server settings. Please enable encryption."},
                )
                return
            if message_dict.get("enc") is True:
                if client.aes_key is None:
                    self._send_safe(
                        client, {"type": "error", "text": "No AES key exchanged yet."}
                    )
                    return
                try:
                    raw_text = aes_decrypt(client.aes_key, raw_text)
                except Exception as exc:
                    log_app("WARN", f"Decryption failed from {client.nickname}: {exc}")
                    self._send_safe(
                        client, {"type": "error", "text": "Failed to decrypt message."}
                    )
                    return

            if "crc" in message_dict:
                given_crc = message_dict["crc"]
                if not isinstance(given_crc, int) or given_crc != crc32_of(raw_text):
                    log_app("WARNING", f"CRC32 checksum mismatch from {client.nickname}")
                    self._send_safe(
                        client,
                        {"type": "error", "text": "Checksum mismatch, message dropped"},
                    )
                    return

            if not client.bucket.allow(
                rate=settings["rate_limit_per_sec"],
                capacity=settings["rate_burst"],
            ):
                netstats.add_violation(client)
                now_mono = time.monotonic()
                if now_mono - client.last_rate_warn >= 1.0:
                    client.last_rate_warn = now_mono
                    log_app("WARNING", f"Rate limit exceeded by {client.nickname}")
                    self._send_safe(
                        client,
                        {"type": "error", "text": "Rate limit exceeded, slow down"},
                    )
                return

            text = raw_text.strip()
            if not text:
                return
            max_len = int(settings["max_message_length"])
            if len(text) > max_len:
                self._send_safe(
                    client,
                    {
                        "type": "error",
                        "text": f"Message too long (max {max_len} chars).",
                    },
                )
                return
            if text.startswith("/"):
                self._handle_command(client, text)
                return

            mute = db.get_mute(client.nickname)
            if mute is not None:
                rem = max(1, mute["until_ts"] - int(time.time()))
                reason_txt = f" ({mute['reason']})" if mute["reason"] else ""
                self._send_safe(
                    client,
                    {
                        "type": "error",
                        "text": f"You are muted for {rem}s{reason_txt}.",
                    },
                )
                return

            with self._lock:
                room = client.room
            if settings["global_read_only"] and not client.is_admin:
                self._send_safe(
                    client,
                    {"type": "error", "text": "Server is currently in global read-only mode."},
                )
                return
            room_meta = db.get_room_meta(room)
            if room_meta and room_meta["read_only"] and not client.is_admin:
                self._send_safe(
                    client,
                    {"type": "error", "text": f"Room #{room} is read-only."},
                )
                return

            allowed, text = self._apply_word_filter(client, text)
            if not allowed:
                return

            now = int(time.time())
            msg_id = db.save_message(now, room, client.nickname, text)
            self.broadcast(
                room,
                {
                    "type": "chat",
                    "id": msg_id,
                    "from": client.nickname,
                    "room": room,
                    "text": text,
                    "ts": now,
                },
            )
            return

        if msg_type == "auth":
            self._handle_auth(client, str(message_dict.get("password", "")))
            return

        if msg_type == "cmd":
            if isinstance(message_dict.get("name"), str):
                name = message_dict["name"].strip().lower()
                arg = str(message_dict.get("target") or message_dict.get("text") or "").strip()
                if name == "encryption":
                    self._set_encryption(client, arg)
                elif name == "report":
                    try:
                        msg_id = int(str(message_dict.get("target", "")).strip())
                    except ValueError:
                        self._send_safe(client, {"type": "error", "text": "Invalid message id for report."})
                        return
                    reason = str(message_dict.get("text", "other")).strip()
                    evidence = message_dict.get("evidence")
                    try:
                        rep = db.create_report(
                            msg_id,
                            client.nickname,
                            reason,
                            evidence=str(evidence)[:2000] if evidence else None,
                        )
                    except ValueError as exc:
                        self._send_safe(client, {"type": "error", "text": str(exc)})
                        return
                    self.emit_admin_event("report_created", report=rep)
                    self._send_safe(
                        client,
                        {
                            "type": "chat",
                            "from": "server",
                            "room": client.room,
                            "text": "Report submitted to moderators.",
                            "ts": int(time.time()),
                        },
                    )
                elif name == "file_cancel":
                    file_manager.cancel(client)
                elif name == "typing":
                    with self._lock:
                        room = client.room
                    self.broadcast(
                        room,
                        {
                            "type": "cmd",
                            "name": "typing",
                            "target": room,
                            "user": client.nickname,
                        },
                        exclude=client,
                    )
                else:
                    self._run_admin_command(client, name, arg, message_dict)
            else:
                self._handle_command(client, str(message_dict.get("text", "")).strip())
            return

        if msg_type == "join":
            room = str(message_dict.get("room", "")).strip()
            if room:
                self.join_room(client, room)
            return

        if msg_type == "leave":
            self.remove_client(client)
            return

        if msg_type == "file_start":
            file_manager.start(
                client,
                name=message_dict.get("name", ""),
                size=message_dict.get("size"),
                chunk_size=message_dict.get("chunk_size"),
                conversation_id=message_dict.get("conversation_id"),
                mime=message_dict.get("mime"),
                kind=message_dict.get("kind", "file"),
                duration=message_dict.get("duration"),
                duration_ms=message_dict.get("duration_ms"),
                waveform_json=message_dict.get("waveform_json"),
                is_hd=message_dict.get("is_hd", False),
                album_name=message_dict.get("album_name"),
                batch_id=message_dict.get("batch_id"),
                batch_index=message_dict.get("batch_index"),
                batch_total=message_dict.get("batch_total"),
                width=message_dict.get("width"),
                height=message_dict.get("height"),
                thumb=message_dict.get("thumb"),
                caption=message_dict.get("caption", ""),
                client_msg_id=message_dict.get("client_msg_id"),
                reply_to=message_dict.get("reply_to"),
            )
            return

        if msg_type == "file_chunk":
            file_manager.chunk(
                client,
                seq=message_dict.get("seq"),
                data_b64=message_dict.get("data"),
                crc=message_dict.get("crc"),
            )
            return

        if msg_type == "file_end":
            result = file_manager.end(client, sha256_hex=message_dict.get("sha256"))
            if result is not None:
                transfer_id, safe_name, file_size = result
                meta = file_manager.get_completed_meta(transfer_id)
                if (
                    meta is not None
                    and meta.get("conversation_id") is not None
                    and client.user_id is not None
                ):
                    self._finalize_conv_file_message(client, meta)
                else:
                    with self._lock:
                        room = client.room
                    self.broadcast(
                        room,
                        {
                            "type": "chat",
                            "from": "server",
                            "room": room,
                            "text": f"{client.nickname} shared file {safe_name} ({file_size} bytes)",
                            "file_url": f"/files/{transfer_id}",
                            "file_name": safe_name,
                            "file_size": file_size,
                            "ts": int(time.time()),
                        },
                    )
            return

        self._send_safe(
            client,
            {"type": "error", "text": f"Unsupported message type: {msg_type!r}"},
        )

    def _handle_command(self, client: Client, raw_cmd: str) -> None:
        """Parse and execute slash commands: /msg, /join, /rooms, /users, /help."""
        parts = raw_cmd.split(maxsplit=2)
        if not parts:
            return
        cmd = parts[0].lower()

        if cmd == "/msg":
            if len(parts) < 3 or not parts[2].strip():
                self._send_safe(
                    client, {"type": "error", "text": "Usage: /msg <user> <text>"}
                )
                return
            self.send_private(client, parts[1], parts[2].strip())
            return

        if cmd == "/join":
            if len(parts) < 2:
                self._send_safe(
                    client, {"type": "error", "text": "Usage: /join <room>"}
                )
                return
            self.join_room(client, parts[1].strip())
            return

        if cmd == "/rooms":
            rooms_str = ", ".join(self.list_rooms())
            self._send_safe(
                client,
                {
                    "type": "chat",
                    "from": "server",
                    "room": client.room,
                    "text": f"Rooms: {rooms_str}",
                    "ts": int(time.time()),
                },
            )
            return

        if cmd == "/users":
            with self._lock:
                room = client.room
            self._send_safe(
                client,
                {"type": "users", "room": room, "users": self.list_users(room)},
            )
            return

        if cmd == "/help":
            self._send_safe(
                client,
                {
                    "type": "chat",
                    "from": "server",
                    "room": client.room,
                    "text": "Commands: /msg <user> <text>, /join <room>, /rooms, /users, /help, /admin <pw>, /kick <user>, /ban <user>, /unban <user>, /announce <text>, /bans",
                    "ts": int(time.time()),
                },
            )
            return

        if cmd == "/admin":
            password = raw_cmd.split(maxsplit=1)[1] if len(parts) >= 2 else ""
            self._handle_auth(client, password)
            return

        if cmd == "/enc":
            mode = parts[1].strip().lower() if len(parts) >= 2 else ""
            self._set_encryption(client, mode)
            return

        if cmd in {"/kick", "/ban", "/unban", "/announce", "/bans", "/mute", "/unmute", "/warn"}:
            arg = raw_cmd.split(maxsplit=1)[1].strip() if len(parts) >= 2 else ""
            self._run_admin_command(client, cmd[1:], arg)
            return

        self._send_safe(
            client,
            {"type": "error", "text": f"Unknown command {cmd!r}. Type /help."},
        )

    def _set_encryption(self, client: Client, mode: str) -> None:
        """Enable or disable per-client AES-GCM encryption."""
        mode = mode.strip().lower()
        if mode not in {"on", "off"}:
            self._send_safe(client, {"type": "error", "text": "Usage: /enc on|off"})
            return

        if mode == "on":
            if client.aes_key is None:
                self._send_safe(
                    client, {"type": "error", "text": "No AES key exchanged yet."}
                )
                return
            with self._lock:
                client.encryption_on = True
            self._send_safe(
                client,
                {
                    "type": "chat",
                    "from": "server",
                    "room": client.room,
                    "text": "Encryption is now ON.",
                    "encryption": True,
                    "ts": int(time.time()),
                },
            )
            return

        with self._lock:
            client.encryption_on = False
        self._send_safe(
            client,
            {
                "type": "chat",
                "from": "server",
                "room": client.room,
                "text": "Encryption is now OFF.",
                "encryption": False,
                "ts": int(time.time()),
            },
        )

    def _handle_auth(self, client: Client, password: str) -> None:
        """Verify admin or moderator password in constant time; close on failure."""
        role: str | None = None
        pw_bytes = password.encode("utf-8")
        if hmac.compare_digest(pw_bytes, ADMIN_PASSWORD.encode("utf-8")):
            role = "admin"
        elif MOD_PASSWORD and hmac.compare_digest(pw_bytes, MOD_PASSWORD.encode("utf-8")):
            role = "moderator"

        if role is not None:
            with self._lock:
                client.is_admin = True
                client.admin_role = role
                room = client.room
            db.add_audit(role, client.nickname, "in_chat_auth", target=client.nickname, ip=client.addr)
            self._send_safe(
                client,
                {
                    "type": "chat",
                    "from": "server",
                    "room": room,
                    "text": f"Authenticated as {role}.",
                    "admin": True,
                    "role": role,
                    "ts": int(time.time()),
                },
            )
            return

        log_app("WARN", f"Failed admin auth from {client.nickname} ({client.addr})")
        db.add_audit("anonymous", client.nickname, "in_chat_auth_failed", target=client.nickname, ip=client.addr)
        self._send_safe(client, {"type": "error", "text": "Invalid admin password."})
        self.remove_client(client, reason="auth failure")
        client.close()

    def _run_admin_command(
        self, client: Client, name: str, arg: str, raw_msg: dict[str, Any] | None = None
    ) -> None:
        """Execute a moderation command after server-side role & permission checks."""
        if not client.is_admin:
            self._send_safe(
                client,
                {"type": "error", "text": "Commands can only be executed by admin"},
            )
            return

        role = client.admin_role or "admin"
        if name in {"ban", "unban", "announce", "bans"} and role != "admin":
            db.add_audit(role, client.nickname, "forbidden", target=arg, detail=name, ip=client.addr)
            self._send_safe(
                client,
                {"type": "error", "text": f"Forbidden: '{name}' requires admin role"},
            )
            return

        now = int(time.time())
        raw_msg = raw_msg or {}

        if name == "kick":
            if not arg:
                self._send_safe(client, {"type": "error", "text": "Usage: /kick <user>"})
                return
            reason = str(raw_msg.get("reason", "")).strip()[:200]
            if self.kick_by_nickname(arg, actor=client.nickname, reason=reason):
                db.add_audit(role, client.nickname, "kick", target=arg, detail=reason, ip=client.addr)
            else:
                self._send_safe(client, {"type": "error", "text": f"User '{arg}' not found."})
            return

        if name == "mute":
            parts = arg.split(maxsplit=2) if arg else []
            target_nick = str(raw_msg.get("target") or (parts[0] if parts else "")).strip()
            mins = raw_msg.get("minutes")
            if mins is None and len(parts) >= 2 and parts[1].isdigit():
                mins = int(parts[1])
            mins = int(mins) if isinstance(mins, int) or (isinstance(mins, str) and mins.isdigit()) else 10
            mins = max(1, min(525600, mins))
            reason = str(raw_msg.get("reason") or (parts[2] if len(parts) >= 3 else "")).strip()[:200]
            if not target_nick:
                self._send_safe(client, {"type": "error", "text": "Usage: /mute <user> [minutes] [reason]"})
                return
            self.mute_user(target_nick, mins, reason, actor=client.nickname, actor_role=role, ip=client.addr)
            return

        if name == "unmute":
            if not arg:
                self._send_safe(client, {"type": "error", "text": "Usage: /unmute <user>"})
                return
            self.unmute_user(arg, actor=client.nickname, actor_role=role, ip=client.addr)
            return

        if name == "warn":
            parts = arg.split(maxsplit=1) if arg else []
            target_nick = str(raw_msg.get("target") or (parts[0] if parts else "")).strip()
            warn_txt = str(raw_msg.get("text") or (parts[1] if len(parts) >= 2 else "")).strip()[:200]
            if not target_nick or not warn_txt:
                self._send_safe(client, {"type": "error", "text": "Usage: /warn <user> <text>"})
                return
            if not self.warn_user(target_nick, warn_txt, actor=client.nickname, actor_role=role, ip=client.addr):
                self._send_safe(client, {"type": "error", "text": f"User '{target_nick}' not found."})
            return

        if name == "ban":
            if not arg:
                self._send_safe(client, {"type": "error", "text": "Usage: /ban <user>"})
                return
            mins = raw_msg.get("minutes")
            reason = str(raw_msg.get("reason", "")).strip()[:200]
            self.ban_user(
                arg,
                reason=reason,
                minutes=int(mins) if isinstance(mins, int) else None,
                actor=client.nickname,
                actor_role=role,
                ip=client.addr,
            )
            return

        if name == "unban":
            if not arg:
                self._send_safe(client, {"type": "error", "text": "Usage: /unban <user>"})
                return
            removed = db.remove_ban(arg)
            if removed:
                db.add_audit(role, client.nickname, "unban", target=arg, ip=client.addr)
            msg_text = f"{arg} was unbanned." if removed else f"{arg} is not in the ban list."
            self._send_safe(
                client,
                {
                    "type": "chat",
                    "from": "server",
                    "room": client.room,
                    "text": msg_text,
                    "ts": now,
                },
            )
            return

        if name == "announce":
            if not arg:
                self._send_safe(client, {"type": "error", "text": "Usage: /announce <text>"})
                return
            db.add_audit(role, client.nickname, "announce", target="all", detail=arg[:120], ip=client.addr)
            with self._lock:
                all_targets = list(self._clients.values())
            banner = {
                "type": "chat",
                "from": "server",
                "room": "all",
                "text": arg,
                "announcement": True,
                "ts": now,
            }
            for target in all_targets:
                self._send_safe(target, banner)
            return

        if name == "bans":
            bans = db.list_bans()
            if not bans:
                summary = "No banned users."
            else:
                summary = "Banned: " + ", ".join(
                    f"{b['nickname']} (by {b['banned_by']})" for b in bans
                )
            self._send_safe(
                client,
                {
                    "type": "chat",
                    "from": "server",
                    "room": client.room,
                    "text": summary,
                    "ts": now,
                },
            )
            return

        self._send_safe(
            client,
            {"type": "error", "text": f"Unknown admin command {name!r}."},
        )

    def kick_by_nickname(self, target_nick: str, actor: str = "admin", reason: str = "") -> bool:
        """Kick an online user by nickname, notify their room, and close them."""
        with self._lock:
            target = self._clients.get(target_nick)
        if target is None:
            return False

        target_room = target.room
        log_app("WARN", f"{target_nick} kicked by {actor}")
        msg = f"You were kicked by admin" + (f" ({reason})" if reason else "")
        self._send_safe(target, {"type": "error", "text": msg})
        self.remove_client(target, reason="kicked")
        target.close()
        self.broadcast(
            target_room,
            {
                "type": "chat",
                "from": "server",
                "room": target_room,
                "text": f"{target_nick} was kicked by admin",
                "ts": int(time.time()),
            },
        )
        self.emit_admin_event("user_kicked", nickname=target_nick, by=actor, reason=reason)
        return True

    def ban_user(
        self,
        target_nick: str,
        reason: str = "",
        minutes: int | None = None,
        actor: str = "admin",
        actor_role: str = "admin",
        ip: str = "",
    ) -> None:
        """Ban a user (permanently or for `minutes`), disconnect if online, and audit."""
        with self._lock:
            target = self._clients.get(target_nick)
        last_addr = target.addr if target is not None else ""
        expires_at = int(time.time()) + minutes * 60 if minutes is not None else None
        db.add_ban(
            target_nick,
            banned_by=actor,
            last_addr=last_addr,
            reason=reason,
            expires_at=expires_at,
            banned_by_role=actor_role,
        )
        db.add_audit(actor_role, actor, "ban", target=target_nick, detail=f"minutes={minutes} {reason}".strip(), ip=ip)
        log_app("WARN", f"{target_nick} banned by {actor}")
        self.emit_admin_event("user_banned", nickname=target_nick, by=actor, reason=reason, minutes=minutes)

        if target is not None:
            target_room = target.room
            self._send_safe(target, {"type": "error", "text": f"You were banned by admin ({reason or 'no reason'})"})
            self.remove_client(target, reason="banned")
            target.close()
            self.broadcast(
                target_room,
                {
                    "type": "chat",
                    "from": "server",
                    "room": target_room,
                    "text": f"{target_nick} was banned by admin",
                    "ts": int(time.time()),
                },
            )

    def mute_user(
        self,
        target_nick: str,
        minutes: int,
        reason: str = "",
        actor: str = "admin",
        actor_role: str = "admin",
        ip: str = "",
    ) -> None:
        """Apply a timed mute to a user and notify them if online."""
        until_ts = int(time.time()) + minutes * 60
        db.add_mute(target_nick, until_ts, reason, actor)
        db.add_audit(actor_role, actor, "mute", target=target_nick, detail=f"{minutes}m {reason}".strip(), ip=ip)
        with self._lock:
            target = self._clients.get(target_nick)
        if target is not None:
            self._send_safe(
                target,
                {"type": "cmd", "name": "muted", "until_ts": until_ts, "reason": reason},
            )

    def unmute_user(
        self,
        target_nick: str,
        actor: str = "admin",
        actor_role: str = "admin",
        ip: str = "",
    ) -> bool:
        """Remove a user's mute and notify them if online."""
        removed = db.remove_mute(target_nick)
        db.add_audit(actor_role, actor, "unmute", target=target_nick, ip=ip)
        with self._lock:
            target = self._clients.get(target_nick)
        if target is not None:
            self._send_safe(target, {"type": "cmd", "name": "unmuted"})
        return removed

    def warn_user(
        self,
        target_nick: str,
        text: str,
        actor: str = "admin",
        actor_role: str = "admin",
        ip: str = "",
    ) -> bool:
        """Send a highlighted warning to an online user."""
        with self._lock:
            target = self._clients.get(target_nick)
        if target is None:
            return False
        db.add_audit(actor_role, actor, "warn", target=target_nick, detail=text, ip=ip)
        self._send_safe(
            target,
            {"type": "cmd", "name": "warn", "text": text, "from": actor, "ts": int(time.time())},
        )
        return True

    def send_admin_message(
        self,
        target_nick: str,
        text: str,
        actor: str = "admin",
        actor_role: str = "admin",
        ip: str = "",
    ) -> bool:
        """Send a private system message from Admin to a specific online user."""
        with self._lock:
            target = self._clients.get(target_nick)
        if target is None:
            return False
        db.add_audit(actor_role, actor, "admin_message", target=target_nick, detail=text, ip=ip)
        self._send_safe(
            target,
            {
                "type": "chat",
                "from": "Admin",
                "to": target_nick,
                "room": target.room,
                "text": text,
                "private": True,
                "ts": int(time.time()),
            },
        )
        return True

    def get_admin_users(self) -> list[dict[str, Any]]:
        """Return live user list enriched with netstats and active mute flag."""
        snap = netstats.snapshot()
        by_nick = {c["nickname"]: c for c in snap.get("connections", [])}
        active_mutes = {m["nickname"]: m for m in db.list_mutes()}
        with self._lock:
            clients = list(self._clients.values())
        out: list[dict[str, Any]] = []
        for c in clients:
            st = by_nick.get(c.nickname, {})
            mute = active_mutes.get(c.nickname.lower())
            out.append(
                {
                    "nickname": c.nickname,
                    "kind": "websocket" if c.kind == "web" else c.kind,
                    "addr": c.addr,
                    "room": c.room,
                    "connected_at": st.get("connected_at"),
                    "latency_ms": st.get("latency_ms"),
                    "muted": mute is not None,
                    "mute_until": mute["until_ts"] if mute else None,
                }
            )
        return out

    def broadcast_room_updated(self, room: str) -> None:
        """Notify all members of `room` that its topic or rules changed."""
        meta = db.get_room_meta(room)
        if meta is None:
            return
        self.broadcast(room, {"type": "cmd", "name": "room_updated", "room": room, "meta": meta})

    def evict_room_to_general(self, room: str) -> None:
        """Move all online members of a deleted room back to #general."""
        with self._lock:
            members = self._room_targets(room)
        for member in members:
            self._send_safe(
                member,
                {
                    "type": "chat",
                    "from": "server",
                    "room": DEFAULT_ROOM,
                    "text": f"Room #{room} was deleted; moved to #{DEFAULT_ROOM}.",
                    "ts": int(time.time()),
                },
            )
            self.join_room(member, DEFAULT_ROOM)

    def broadcast_message_deleted(self, room: str, msg_id: int) -> None:
        """Broadcast live soft-deletion notice so clients remove the message."""
        self.broadcast(room, {"type": "cmd", "name": "message_deleted", "id": msg_id})

    def get_admin_rooms(self) -> list[dict[str, Any]]:
        """Return all rooms with live member count and DB metadata."""
        meta_list = db.list_rooms_meta()
        with self._lock:
            live_counts = {r: len(m) for r, m in self._rooms.items()}
        for item in meta_list:
            item["members"] = live_counts.get(item["name"], 0)
        return meta_list

    def start_heartbeat(self) -> None:
        """Start the background heartbeat thread once to ping clients and reap timeouts."""
        with self._lock:
            if self._heartbeat_started:
                return
            self._heartbeat_started = True

        def _loop() -> None:
            last_purge_mono = 0.0
            while True:
                time.sleep(HEARTBEAT_INTERVAL)
                now_mono = time.monotonic()
                now_ts = int(time.time())

                with self._lock:
                    self._ping_seq += 1
                    ping_id = self._ping_seq
                    clients = list(self._clients.values())
                    for c in clients:
                        self._pending_pings[(id(c), ping_id)] = now_mono
                    hb_timeout = int(db.get_setting("heartbeat_timeout"))
                    # Prune stale pending ping timestamps
                    cutoff = now_mono - (hb_timeout * 2)
                    for k in [k for k, v in self._pending_pings.items() if v < cutoff]:
                        del self._pending_pings[k]

                for c in clients:
                    self._send_safe(c, {"type": "ping", "id": ping_id, "ts": now_ts})

                for stale in netstats.get_stale_clients(hb_timeout):
                    log_app("WARN", f"{stale.nickname} timed out (heartbeat timeout)")
                    self._send_safe(stale, {"type": "error", "text": "Heartbeat timeout"})
                    self.remove_client(stale, reason="heartbeat timeout")
                    stale.close()

                self._reap_ringing_calls()
                if now_mono - last_purge_mono >= 60.0:
                    last_purge_mono = now_mono
                    try:
                        db.purge_expired_ephemeral(now_ts)
                    except Exception:
                        pass

        threading.Thread(target=_loop, daemon=True, name="heartbeat").start()

    def online_user_ids(self) -> set[int]:
        """Return set of currently connected user_ids."""
        with self._lock:
            return set(self._user_clients.keys())

    def send_to_user(self, user_id: int, message_dict: dict[str, Any]) -> bool:
        """Send message_dict to all active sessions of user_id. Returns True if any online."""
        with self._lock:
            targets = list(self._user_clients.get(user_id, []))
        for t in targets:
            self._send_safe(t, message_dict)
        return len(targets) > 0

    def send_to_user_protocol(
        self,
        user_id: int,
        v1_dict: dict[str, Any],
        v2_dict: dict[str, Any] | None = None,
    ) -> bool:
        """Send protocol-matched payload to all active sessions of user_id."""
        with self._lock:
            targets = list(self._user_clients.get(user_id, []))
        for t in targets:
            payload = v2_dict if (v2_dict is not None and t.protocol == "v2") else v1_dict
            self._send_safe(t, payload)
        return len(targets) > 0

    def broadcast_to_conv(
        self,
        conversation_id: int,
        message_dict: dict[str, Any],
        v2_dict: dict[str, Any] | None = None,
    ) -> None:
        """Send message_dict to every online member of conversation_id."""
        for m_uid in db.get_conversation_member_ids(conversation_id):
            self.send_to_user_protocol(m_uid, message_dict, v2_dict)

    def _broadcast_presence(self, user_id: int, online: bool, last_seen: int | None) -> None:
        """Push presence event to shared-conversation users who are allowed to see it."""
        peer_ids = db.get_shared_conversation_user_ids(user_id)
        for peer_id in peer_ids:
            if not db.can_see_presence(peer_id, user_id):
                continue
            self.send_to_user_protocol(
                peer_id,
                {
                    "type": "presence",
                    "user_id": user_id,
                    "online": online,
                    "last_seen": last_seen,
                },
                {
                    "type": "presence:update",
                    "user_id": user_id,
                    "is_online": online,
                    "online": online,
                    "last_seen_at": last_seen,
                },
            )

    def refresh_presence_for_user(self, user_id: int) -> None:
        """Re-broadcast presence state after privacy settings change (e.g. show_active)."""
        with self._lock:
            is_online = user_id in self._user_clients
        u = db.get_user_by_id(user_id)
        last_seen = None if is_online else (u["last_seen_at"] if u else int(time.time()))
        peer_ids = db.get_shared_conversation_user_ids(user_id)
        for peer_id in peer_ids:
            can_see = db.can_see_presence(peer_id, user_id)
            out_online = is_online if can_see else False
            out_last_seen = last_seen if can_see else None
            self.send_to_user_protocol(
                peer_id,
                {
                    "type": "presence",
                    "user_id": user_id,
                    "online": out_online,
                    "last_seen": out_last_seen,
                },
                {
                    "type": "presence:update",
                    "user_id": user_id,
                    "is_online": out_online,
                    "online": out_online,
                    "last_seen_at": out_last_seen,
                },
            )

    def _format_msg_new(self, row: dict[str, Any]) -> dict[str, Any]:
        cid = int(row["conversation_id"])
        mid = int(row["id"])
        is_del = row.get("deleted_at") is not None
        is_e2ee = bool(row.get("e2ee"))
        r_id = row.get("reply_to_id")
        txt = "This message was deleted" if is_del else (None if is_e2ee else (row["text"] or ""))
        ts_val = int(row["ts"])
        sid = int(row["sender_id"])
        nick_map = db.get_conversation_member_nicknames(cid)
        dname = row.get("sender_display_name") or row.get("sender_username") or "system"
        meta_obj = None if is_del else db._parse_attachment(row.get("metadata_json"))
        poll_obj = None
        if not is_del and (row.get("kind") == "poll") and isinstance(meta_obj, dict) and meta_obj.get("poll_id"):
            poll_obj = db.get_poll_state(int(meta_obj["poll_id"]))
        return {
            "type": "msg_new",
            "id": mid,
            "server_msg_id": mid,
            "conversation_id": cid,
            "sender_id": sid,
            "sender_username": row.get("sender_username") or "system",
            "sender_display_name": dname,
            "sender_display_label": nick_map.get(sid) or dname,
            "sender_avatar_color": int(row.get("sender_avatar_color") or 0),
            "sender_avatar_data": row.get("sender_avatar_data"),
            "client_msg_id": row["client_msg_id"],
            "kind": row.get("kind") or "text",
            "e2ee": is_e2ee,
            "envelope": None if (is_del or not is_e2ee) else db._parse_attachment(row.get("envelope")),
            "key_id": row.get("key_id"),
            "text": txt,
            "content": txt,
            "attachment": None if is_del else db._parse_attachment(row.get("attachment_json")),
            "metadata": meta_obj,
            "poll": poll_obj,
            "is_vanish": bool(row.get("is_vanish")),
            "expires_at": int(row["expires_at"]) if row.get("expires_at") is not None else None,
            "mentions": [] if is_del else db._parse_json_list(row.get("mentions_json")),
            "deleted": is_del,
            "deleted_for_all_at": row.get("deleted_for_all_at") or row.get("deleted_at"),
            "deleted_by": row.get("deleted_by"),
            "forwarded": bool(row.get("forwarded_from_id")),
            "forwarded_from_id": row.get("forwarded_from_id"),
            "pinned_at": row.get("pinned_at"),
            "pinned_by": row.get("pinned_by"),
            "reply_to_id": r_id,
            "reply_preview": None if is_e2ee else (db.get_reply_preview(r_id, cid) if r_id else None),
            "reactions": db.get_message_reactions(mid),
            "ts": ts_val,
            "created_at": ts_val,
            "edited_at": row.get("edited_at"),
        }

    @staticmethod
    def _as_v2_msg_new(payload: dict[str, Any]) -> dict[str, Any]:
        return {**payload, "type": "message:new"}

    @staticmethod
    def _ack_pair(
        client_msg_id: str,
        saved: dict[str, Any],
        status: str,
        attachment: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        mid = int(saved["id"])
        ts_val = int(saved["ts"])
        v1 = {
            "type": "msg_ack",
            "client_msg_id": client_msg_id,
            "id": mid,
            "ts": ts_val,
            "status": status,
        }
        v2 = {
            "type": "message:ack",
            "client_msg_id": client_msg_id,
            "id": mid,
            "server_msg_id": mid,
            "created_at": ts_val,
            "ts": ts_val,
            "status": status,
        }
        if attachment is not None:
            v1["attachment"] = attachment
            v2["attachment"] = attachment
        return v1, v2

    def notify_key_changed(self, user_id: int, display_name: str, new_key_id: str) -> None:
        """Insert a security-code-changed system message into every DM and notify peers."""
        dm_list = db.get_user_dm_conversations(user_id)
        for conv_id, peer_id in dm_list:
            cmid = f"keychg-{user_id}-{new_key_id}-{int(time.time() * 1000)}"
            saved, is_dup = db.save_conv_message(
                conv_id,
                0,
                cmid,
                f"Security code with {display_name} changed",
                kind="system",
            )
            if not is_dup:
                payload = self._format_msg_new(saved)
                v2_payload = self._as_v2_msg_new(payload)
                self.send_to_user_protocol(user_id, payload, v2_payload)
                self.send_to_user_protocol(peer_id, payload, v2_payload)
            ev = {
                "type": "key_changed",
                "user_id": user_id,
                "conversation_id": conv_id,
                "key_id": new_key_id,
            }
            self.send_to_user(peer_id, ev)
            self.send_to_user(user_id, ev)

    @staticmethod
    def _validate_e2ee_envelope(env: Any) -> dict[str, Any] | None:
        """Validate a v1 E2EE envelope object without logging its ciphertext."""
        if not isinstance(env, dict):
            return None
        if env.get("e2ee") != "v1":
            return None
        n = env.get("n")
        nonce = env.get("nonce")
        ct = env.get("ct")
        skid = env.get("sender_key_id")
        if not isinstance(n, int) or isinstance(n, bool) or n < 0:
            return None
        if not isinstance(nonce, str) or not nonce or len(nonce) > 64:
            return None
        if not isinstance(ct, str) or not ct or len(ct) > 32768:
            return None
        if not isinstance(skid, str) or not skid or len(skid) > 64:
            return None
        return {"e2ee": "v1", "n": n, "nonce": nonce, "ct": ct, "sender_key_id": skid}

    def deliver_offline_messages(self, client: Client) -> None:
        """Send undelivered messages in batches of 200 and notify online senders."""
        if client.user_id is None:
            return
        uid = client.user_id
        while True:
            batch = db.get_undelivered_messages_for_user(uid, batch_size=200)
            if not batch:
                break
            delivered_by_sender_conv: dict[tuple[int, int], list[int]] = {}
            for m in batch:
                v1_m = self._format_msg_new(m)
                self._send_safe(client, self._as_v2_msg_new(v1_m) if client.protocol == "v2" else v1_m)
                newly = db.mark_message_delivered(int(m["id"]), uid)
                if newly:
                    key = (int(m["sender_id"]), int(m["conversation_id"]))
                    delivered_by_sender_conv.setdefault(key, []).append(int(m["id"]))

            for (sender_id, conv_id), mids in delivered_by_sender_conv.items():
                member_ids = db.get_conversation_member_ids(conv_id)
                ready_ids = [
                    mid
                    for mid in mids
                    if db.get_message_tick_status(mid, sender_id, member_ids, allow_read_ticks=False)
                    in {"delivered", "read"}
                ]
                if ready_ids:
                    self.send_to_user_protocol(
                        sender_id,
                        {
                            "type": "receipt",
                            "conversation_id": conv_id,
                            "message_ids": ready_ids,
                            "status": "delivered",
                            "user_id": uid,
                        },
                        {
                            "type": "message:delivered",
                            "conversation_id": conv_id,
                            "message_ids": ready_ids,
                            "message_id": ready_ids[-1],
                            "status": "delivered",
                            "user_id": uid,
                        },
                    )
            if len(batch) < 200:
                break

    def notify_read_receipts(
        self, conversation_id: int, reader_id: int, newly_read: list[dict[str, Any]]
    ) -> None:
        """Emit 'read' receipts to online senders when both sides have read_receipts on."""
        if not newly_read:
            return
        if not db.get_user_settings(reader_id)["read_receipts"]:
            return
        member_ids = db.get_conversation_member_ids(conversation_id)
        by_sender: dict[int, list[int]] = {}
        for item in newly_read:
            sid = item["sender_id"]
            if sid == reader_id:
                continue
            by_sender.setdefault(sid, []).append(item["id"])
        for sid, mids in by_sender.items():
            if db.is_restricted(reader_id, sid):
                continue
            if not db.get_user_settings(sid)["read_receipts"]:
                continue
            read_ids = [
                mid
                for mid in mids
                if db.get_message_tick_status(mid, sid, member_ids, allow_read_ticks=True) == "read"
            ]
            if read_ids:
                self.send_to_user_protocol(
                    sid,
                    {
                        "type": "receipt",
                        "conversation_id": conversation_id,
                        "message_ids": read_ids,
                        "status": "read",
                        "user_id": reader_id,
                    },
                    {
                        "type": "message:read",
                        "conversation_id": conversation_id,
                        "message_ids": read_ids,
                        "last_read_message_id": max(read_ids),
                        "status": "read",
                        "user_id": reader_id,
                    },
                )

    def _finalize_conv_file_message(self, client: Client, meta: dict[str, Any]) -> None:
        """Create and deliver a normal kind='file' message with attachment metadata."""
        if client.user_id is None:
            return
        uid = client.user_id
        conv_id = int(meta["conversation_id"])
        caption = str(meta.get("caption") or "").strip()
        if caption:
            allowed, caption = self._apply_word_filter(client, caption)
            if not allowed:
                caption = ""

        wf_list = None
        if meta.get("waveform_json"):
            try:
                wf_list = json.loads(meta["waveform_json"])
            except Exception:
                wf_list = None
        attachment = {
            "file_id": meta["file_id"],
            "name": meta["name"],
            "size": meta["size"],
            "mime": meta["mime"],
            "kind": meta["kind"],
            "duration": meta.get("duration"),
            "duration_ms": meta.get("duration_ms"),
            "waveform": wf_list,
            "waveform_json": meta.get("waveform_json"),
            "is_hd": bool(meta.get("is_hd")),
            "album_name": meta.get("album_name"),
            "batch_id": meta.get("batch_id"),
            "batch_index": meta.get("batch_index"),
            "batch_total": meta.get("batch_total"),
            "width": meta.get("width"),
            "height": meta.get("height"),
            "thumb": meta.get("thumb"),
        }
        client_msg_id = str(meta.get("client_msg_id") or f"file-{meta['file_id']}")
        reply_to = meta.get("reply_to") if isinstance(meta.get("reply_to"), int) else None

        conv_meta_f = db.get_conversation_for_user(conv_id, uid)
        f_vanish = bool(conv_meta_f.get("vanish_mode")) if conv_meta_f else False
        f_disp = conv_meta_f.get("disappearing_sec") if conv_meta_f else None
        f_exp = (int(time.time()) + int(f_disp)) if f_disp else None
        try:
            saved, is_dup = db.save_conv_message(
                conv_id,
                uid,
                client_msg_id,
                caption,
                kind="file",
                reply_to_id=reply_to,
                attachment=attachment,
                is_vanish=f_vanish,
                expires_at=f_exp,
            )
        except ValueError as exc:
            self._send_safe(client, {"type": "error", "text": str(exc)})
            return

        db.link_file_to_message(meta["file_id"], int(saved["id"]))
        member_ids = db.get_conversation_member_ids(conv_id)
        sender_rr = db.get_user_settings(uid)["read_receipts"]

        if is_dup:
            tick = db.get_message_tick_status(int(saved["id"]), uid, member_ids, allow_read_ticks=sender_rr)
            v1_ack, v2_ack = self._ack_pair(client_msg_id, saved, tick, attachment=attachment)
            self._send_safe(client, v2_ack if client.protocol == "v2" else v1_ack)
            return

        payload = self._format_msg_new(saved)
        v2_payload = self._as_v2_msg_new(payload)
        conv_row = db._run_query("SELECT type FROM conversations WHERE id = ?", (conv_id,), fetch="one")
        conv_type = conv_row["type"] if conv_row else "group"
        for m_uid in member_ids:
            if m_uid != uid and conv_type == "dm" and db.is_blocked(m_uid, uid):
                continue
            out_v1 = payload
            out_v2 = v2_payload
            if m_uid != uid and db.is_blocked(m_uid, uid):
                out_v1 = {**payload, "blocked_sender": True}
                out_v2 = {**v2_payload, "blocked_sender": True}
            delivered = self.send_to_user_protocol(m_uid, out_v1, out_v2)
            if m_uid != uid and delivered:
                db.mark_message_delivered(int(saved["id"]), m_uid)

        tick = db.get_message_tick_status(int(saved["id"]), uid, member_ids, allow_read_ticks=sender_rr)
        v1_ack, v2_ack = self._ack_pair(client_msg_id, saved, tick, attachment=attachment)
        self.send_to_user_protocol(uid, v1_ack, v2_ack)

    def _handle_msg_send(self, client: Client, msg: dict[str, Any]) -> None:
        """Handle conversation-based msg_send with idempotency, receipts, and security checks."""
        if client.user_id is None:
            self._send_safe(client, {"type": "error", "text": "Authentication required."})
            return
        uid = client.user_id
        conv_id = msg.get("conversation_id")
        client_msg_id = str(msg.get("client_msg_id") or "").strip()
        if not isinstance(conv_id, int) or not client_msg_id:
            self._send_safe(client, {"type": "error", "text": "Invalid conversation_id or client_msg_id."})
            return
        if not db.is_conversation_member(conv_id, uid):
            self._send_safe(client, {"type": "error", "text": "Conversation not found."})
            return

        conv_meta = db.get_conversation_for_user(conv_id, uid)
        if conv_meta and conv_meta["type"] == "dm":
            mids_dm = db.get_conversation_member_ids(conv_id)
            other_dm_id = next((m for m in mids_dm if m != uid), None)
            if other_dm_id is not None and db._is_blocked_between(uid, other_dm_id):
                self._send_safe(client, {"type": "error", "text": "Cannot send messages to a blocked user."})
                return
            if conv_meta.get("is_request"):
                # Replying to a Message Request accepts it on sender's side (unless restricted? Only creator->receiver)
                db._run_query(
                    "UPDATE conversation_members SET is_request = 0 WHERE conversation_id = ? AND user_id = ?",
                    (conv_id, uid),
                )

        settings = db.get_runtime_settings()
        raw_env = msg.get("envelope")
        is_e2ee_msg = raw_env is not None

        if is_e2ee_msg:
            env = self._validate_e2ee_envelope(raw_env)
            if env is None:
                self._send_safe(client, {"type": "error", "text": "Invalid E2EE envelope."})
                return
            env_str = json.dumps(env, separators=(",", ":"), sort_keys=True)
            if "crc" in msg:
                given_crc = msg["crc"]
                if not isinstance(given_crc, int) or given_crc not in {
                    crc32_of(env_str),
                    crc32_of(env["ct"]),
                }:
                    self._send_safe(client, {"type": "error", "text": "Checksum mismatch, message dropped"})
                    return
            if not client.bucket.allow(
                rate=settings["rate_limit_per_sec"],
                capacity=settings["rate_burst"],
            ):
                netstats.add_violation(client)
                self._send_safe(client, {"type": "error", "text": "Rate limit exceeded, slow down"})
                return
            max_ct = max(4096, int(settings["max_message_length"]) * 8)
            if len(env["ct"]) > max_ct:
                self._send_safe(client, {"type": "error", "text": "Encrypted message too large."})
                return
            mute = db.get_mute(client.nickname)
            if mute is not None:
                rem = max(1, mute["until_ts"] - int(time.time()))
                self._send_safe(client, {"type": "error", "text": f"You are muted for {rem}s."})
                return
            if settings["global_read_only"] and not client.is_admin:
                self._send_safe(client, {"type": "error", "text": "Server is currently in global read-only mode."})
                return

            reply_to = (
                msg.get("reply_to")
                if isinstance(msg.get("reply_to"), int)
                else (
                    msg.get("reply_to_id")
                    if isinstance(msg.get("reply_to_id"), int)
                    else (
                        msg.get("reply_to_message_id")
                        if isinstance(msg.get("reply_to_message_id"), int)
                        else None
                    )
                )
            )
            fwd_from = msg.get("forwarded_from_id") if isinstance(msg.get("forwarded_from_id"), int) else None
            mentions = db.parse_conversation_mentions(conv_id, None, msg.get("mentions"))
            e2ee_vanish = bool(conv_meta.get("vanish_mode")) if conv_meta else False
            e2ee_disp = conv_meta.get("disappearing_sec") if conv_meta else None
            e2ee_exp = (int(time.time()) + int(e2ee_disp)) if e2ee_disp else None
            try:
                saved, is_dup = db.save_conv_message(
                    conv_id,
                    uid,
                    client_msg_id,
                    None,
                    kind="text",
                    reply_to_id=reply_to,
                    e2ee=True,
                    envelope=env,
                    key_id=env["sender_key_id"],
                    forwarded_from_id=fwd_from,
                    mentions=mentions,
                    is_vanish=e2ee_vanish,
                    expires_at=e2ee_exp,
                )
            except ValueError as exc:
                self._send_safe(client, {"type": "error", "text": str(exc)})
                return
        else:
            # Enforce require_e2ee_for_dm when both DM participants have uploaded public keys
            conv_row_chk = db._run_query("SELECT type FROM conversations WHERE id = ?", (conv_id,), fetch="one")
            if conv_row_chk and conv_row_chk["type"] == "dm" and settings.get("require_e2ee_for_dm", True):
                mids = db.get_conversation_member_ids(conv_id)
                if len(mids) == 2 and all(db.get_active_user_key(m) is not None for m in mids):
                    self._send_safe(
                        client,
                        {"type": "error", "text": "End-to-end encryption is required for this DM."},
                    )
                    return

            if settings["require_encryption"] and msg.get("enc") is not True and not client.is_admin:
                self._send_safe(
                    client,
                    {"type": "error", "text": "Encryption is required by server settings."},
                )
                return

            raw_val = msg.get("text") if msg.get("text") is not None else msg.get("content", "")
            raw_text = str(raw_val)
            if msg.get("enc") is True:
                if client.aes_key is None:
                    self._send_safe(client, {"type": "error", "text": "No AES key exchanged yet."})
                    return
                try:
                    raw_text = aes_decrypt(client.aes_key, raw_text)
                except Exception:
                    self._send_safe(client, {"type": "error", "text": "Failed to decrypt message."})
                    return

            if "crc" in msg:
                given_crc = msg["crc"]
                if not isinstance(given_crc, int) or given_crc != crc32_of(raw_text):
                    self._send_safe(client, {"type": "error", "text": "Checksum mismatch, message dropped"})
                    return

            if not client.bucket.allow(
                rate=settings["rate_limit_per_sec"],
                capacity=settings["rate_burst"],
            ):
                netstats.add_violation(client)
                self._send_safe(client, {"type": "error", "text": "Rate limit exceeded, slow down"})
                return

            req_kind = str(msg.get("kind") or msg.get("msg_type") or "text").strip().lower()
            if req_kind not in {"text", "system", "file", "sticker", "gif", "poll", "location"}:
                req_kind = "text"
            raw_meta = msg.get("metadata") if isinstance(msg.get("metadata"), dict) else None
            rich_meta: dict[str, Any] | None = None

            text = raw_text.strip()
            if req_kind == "sticker":
                if not raw_meta or not str(raw_meta.get("sticker_id") or "").strip():
                    self._send_safe(client, {"type": "error", "text": "Invalid sticker payload."})
                    return
                rich_meta = {
                    "sticker_id": str(raw_meta.get("sticker_id"))[:64],
                    "pack": str(raw_meta.get("pack") or "default")[:40],
                    "label": str(raw_meta.get("label") or "Sticker")[:60],
                }
                if not text:
                    text = f"Sticker: {rich_meta['label']}"
            elif req_kind == "gif":
                g_url = str((raw_meta or {}).get("url") or "").strip()
                if not (
                    g_url.startswith("https://")
                    or g_url.startswith("http://")
                    or g_url.startswith("/static/")
                    or g_url.startswith("/api/gifs/builtin/")
                ):
                    self._send_safe(client, {"type": "error", "text": "Invalid GIF URL."})
                    return
                p_url = str((raw_meta or {}).get("preview_url") or g_url).strip()
                if not (
                    p_url.startswith("https://")
                    or p_url.startswith("http://")
                    or p_url.startswith("/static/")
                    or p_url.startswith("/api/gifs/builtin/")
                ):
                    p_url = g_url
                rich_meta = {
                    "gif_id": str((raw_meta or {}).get("gif_id") or "")[:64],
                    "url": g_url[:1024],
                    "preview_url": p_url[:1024],
                    "title": str((raw_meta or {}).get("title") or "GIF")[:100],
                    "provider": str((raw_meta or {}).get("provider") or "builtin")[:32],
                }
                if not text:
                    text = f"GIF: {rich_meta['title']}"
            elif req_kind == "location":
                try:
                    lat = float((raw_meta or {}).get("lat"))
                    lng = float((raw_meta or {}).get("lng"))
                except (TypeError, ValueError):
                    self._send_safe(client, {"type": "error", "text": "Valid lat and lng are required."})
                    return
                if not (-90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0):
                    self._send_safe(client, {"type": "error", "text": "Location coordinates out of range."})
                    return
                lbl = str((raw_meta or {}).get("label") or "Shared location").strip()[:200]
                rich_meta = {"lat": round(lat, 6), "lng": round(lng, 6), "label": lbl}
                if not text:
                    text = f"📍 {lbl}"
            elif not text:
                return
            max_len = int(settings["max_message_length"])
            if len(text) > max_len:
                self._send_safe(client, {"type": "error", "text": f"Message too long (max {max_len} chars)."})
                return

            mute = db.get_mute(client.nickname)
            if mute is not None:
                rem = max(1, mute["until_ts"] - int(time.time()))
                self._send_safe(client, {"type": "error", "text": f"You are muted for {rem}s."})
                return

            if settings["global_read_only"] and not client.is_admin:
                self._send_safe(client, {"type": "error", "text": "Server is currently in global read-only mode."})
                return

            conv_info = db.get_conversation_for_user(conv_id, uid)
            if conv_info and conv_info["type"] == "group":
                if conv_info.get("announce_only") and conv_info.get("my_role") != "admin" and not client.is_admin:
                    self._send_safe(client, {"type": "error", "text": "Only group admins can send messages in this group."})
                    return
                rmeta = db.get_room_meta(conv_info.get("name", ""))
                if rmeta and rmeta["read_only"] and not client.is_admin:
                    self._send_safe(client, {"type": "error", "text": f"Group '{conv_info['name']}' is read-only."})
                    return

            allowed, text = self._apply_word_filter(client, text)
            if not allowed:
                return

            rate_limited, _flagged = db.check_dm_spam_heuristic(uid, conv_id, text)
            if rate_limited:
                self._send_safe(client, {"type": "error", "text": "Spam rate limit exceeded, slow down."})
                return

            kind = req_kind
            reply_to = (
                msg.get("reply_to")
                if isinstance(msg.get("reply_to"), int)
                else (
                    msg.get("reply_to_id")
                    if isinstance(msg.get("reply_to_id"), int)
                    else (
                        msg.get("reply_to_message_id")
                        if isinstance(msg.get("reply_to_message_id"), int)
                        else None
                    )
                )
            )
            fwd_from = msg.get("forwarded_from_id") if isinstance(msg.get("forwarded_from_id"), int) else None
            mentions = db.parse_conversation_mentions(conv_id, text, msg.get("mentions"))

            msg_vanish = bool(conv_info.get("vanish_mode")) if conv_info else (bool(conv_meta.get("vanish_mode")) if conv_meta else False)
            msg_disp = conv_info.get("disappearing_sec") if conv_info else (conv_meta.get("disappearing_sec") if conv_meta else None)
            msg_exp = (int(time.time()) + int(msg_disp)) if msg_disp else None
            try:
                saved, is_dup = db.save_conv_message(
                    conv_id,
                    uid,
                    client_msg_id,
                    text,
                    kind=kind,
                    reply_to_id=reply_to,
                    forwarded_from_id=fwd_from,
                    mentions=mentions,
                    metadata=rich_meta,
                    is_vanish=msg_vanish,
                    expires_at=msg_exp,
                )
            except ValueError as exc:
                self._send_safe(client, {"type": "error", "text": str(exc)})
                return
        member_ids = db.get_conversation_member_ids(conv_id)
        sender_rr = db.get_user_settings(uid)["read_receipts"]

        if is_dup:
            tick = db.get_message_tick_status(int(saved["id"]), uid, member_ids, allow_read_ticks=sender_rr)
            v1_ack, v2_ack = self._ack_pair(client_msg_id, saved, tick)
            self._send_safe(client, v2_ack if client.protocol == "v2" else v1_ack)
            return

        payload = self._format_msg_new(saved)
        v2_payload = self._as_v2_msg_new(payload)
        conv_row = db._run_query("SELECT type FROM conversations WHERE id = ?", (conv_id,), fetch="one")
        conv_type = conv_row["type"] if conv_row else "group"
        for m_uid in member_ids:
            if m_uid != uid and conv_type == "dm" and db.is_blocked(m_uid, uid):
                # Silently do not deliver DM to blocker (sender only ever sees single tick)
                continue
            out_v1 = payload
            out_v2 = v2_payload
            if m_uid != uid and db.is_blocked(m_uid, uid):
                out_v1 = {**payload, "blocked_sender": True}
                out_v2 = {**v2_payload, "blocked_sender": True}
            delivered = self.send_to_user_protocol(m_uid, out_v1, out_v2)
            if m_uid != uid and delivered:
                db.mark_message_delivered(int(saved["id"]), m_uid)

        tick = db.get_message_tick_status(int(saved["id"]), uid, member_ids, allow_read_ticks=sender_rr)
        v1_ack, v2_ack = self._ack_pair(client_msg_id, saved, tick)
        self.send_to_user_protocol(uid, v1_ack, v2_ack)

    def _handle_message_delivered(self, client: Client, msg: dict[str, Any]) -> None:
        """Record client-acknowledged message delivery and notify online senders."""
        if client.user_id is None:
            return
        uid = client.user_id
        conv_id = msg.get("conversation_id")
        if not isinstance(conv_id, int) or not db.is_conversation_member(conv_id, uid):
            return
        raw_ids = msg.get("message_ids")
        if isinstance(raw_ids, list) and raw_ids:
            mids = [int(x) for x in raw_ids if isinstance(x, int)]
        elif isinstance(msg.get("message_id"), int):
            mids = [int(msg["message_id"])]
        elif isinstance(msg.get("id"), int):
            mids = [int(msg["id"])]
        else:
            return
        if not mids:
            return
        member_ids = db.get_conversation_member_ids(conv_id)
        by_sender: dict[int, list[int]] = {}
        for mid in mids:
            row = db.get_message_by_id(mid)
            if row is None or int(row["conversation_id"]) != conv_id or int(row["sender_id"]) == uid:
                continue
            if row.get("deleted_at") is not None:
                continue
            if db.mark_message_delivered(mid, uid):
                by_sender.setdefault(int(row["sender_id"]), []).append(mid)
        for sid, smids in by_sender.items():
            ready_ids = [
                mid
                for mid in smids
                if db.get_message_tick_status(mid, sid, member_ids, allow_read_ticks=False) in {"delivered", "read"}
            ]
            if ready_ids:
                self.send_to_user_protocol(
                    sid,
                    {
                        "type": "receipt",
                        "conversation_id": conv_id,
                        "message_ids": ready_ids,
                        "status": "delivered",
                        "user_id": uid,
                    },
                    {
                        "type": "message:delivered",
                        "conversation_id": conv_id,
                        "message_ids": ready_ids,
                        "message_id": ready_ids[-1],
                        "status": "delivered",
                        "user_id": uid,
                    },
                )

    def _handle_receipt(self, client: Client, msg: dict[str, Any]) -> None:
        """Handle read receipt from a client."""
        if client.user_id is None:
            return
        conv_id = msg.get("conversation_id")
        if not isinstance(conv_id, int) or not db.is_conversation_member(conv_id, client.user_id):
            return
        if msg.get("type") != "message:read" and msg.get("status") != "read":
            return
        mids = msg.get("message_ids")
        up_to = msg.get("up_to_id")
        if up_to is None:
            up_to = msg.get("last_read_message_id")
        if up_to is None:
            up_to = msg.get("message_id")
        if isinstance(mids, list) and mids:
            max_id = max(int(x) for x in mids if isinstance(x, int))
        elif isinstance(up_to, int):
            max_id = up_to
        else:
            return
        newly = db.mark_messages_read(conv_id, client.user_id, max_id)
        self.notify_read_receipts(conv_id, client.user_id, newly)
        # Sync read state across ALL of the reader's own active devices so unread badges clear immediately
        self.send_to_user_protocol(
            client.user_id,
            {
                "type": "receipt",
                "conversation_id": conv_id,
                "last_read_message_id": max_id,
                "status": "read",
                "user_id": client.user_id,
                "self_sync": True,
            },
            {
                "type": "message:read",
                "conversation_id": conv_id,
                "last_read_message_id": max_id,
                "message_id": max_id,
                "user_id": client.user_id,
                "self_sync": True,
            },
        )

    def _handle_typing(self, client: Client, msg: dict[str, Any]) -> None:
        """Broadcast throttled (1/2s) typing indicator to other conversation members."""
        if client.user_id is None:
            return
        conv_id = msg.get("conversation_id")
        if not isinstance(conv_id, int) or not db.is_conversation_member(conv_id, client.user_id):
            return
        mtype = msg.get("type")
        is_on = True if mtype == "typing:start" else (False if mtype == "typing:stop" else bool(msg.get("on", True)))
        now = time.monotonic()
        key = (client.user_id, conv_id)
        with self._lock:
            last = self._typing_last.get(key, 0.0)
            if now - last < 2.0 and is_on:
                return
            self._typing_last[key] = now
        u_row = db.get_user_by_id(client.user_id)
        disp = (u_row.get("display_name") if u_row else None) or client.nickname
        v1_ev = {
            "type": "typing",
            "conversation_id": conv_id,
            "user_id": client.user_id,
            "display_name": disp,
            "on": is_on,
        }
        v2_ev = {
            "type": "typing:start" if is_on else "typing:stop",
            "conversation_id": conv_id,
            "user_id": client.user_id,
            "display_name": disp,
            "on": is_on,
        }
        for m_uid in db.get_conversation_member_ids(conv_id):
            if m_uid != client.user_id and not db._is_blocked_between(client.user_id, m_uid):
                self.send_to_user_protocol(m_uid, v1_ev, v2_ev)

    def _handle_msg_edit(self, client: Client, msg: dict[str, Any]) -> None:
        """Edit an existing text message within edit_window_minutes."""
        if client.user_id is None:
            return
        msg_id = msg.get("id") if isinstance(msg.get("id"), int) else msg.get("message_id")
        if not isinstance(msg_id, int):
            self._send_safe(client, {"type": "error", "text": "Invalid message id."})
            return

        settings = db.get_runtime_settings()
        if not client.bucket.allow(
            rate=settings["rate_limit_per_sec"],
            capacity=settings["rate_burst"],
        ):
            netstats.add_violation(client)
            self._send_safe(client, {"type": "error", "text": "Rate limit exceeded, slow down"})
            return

        raw_env = msg.get("envelope")
        if raw_env is not None:
            env = self._validate_e2ee_envelope(raw_env)
            if env is None:
                self._send_safe(client, {"type": "error", "text": "Invalid E2EE envelope."})
                return
            mute = db.get_mute(client.nickname)
            if mute is not None:
                rem = max(1, mute["until_ts"] - int(time.time()))
                self._send_safe(client, {"type": "error", "text": f"You are muted for {rem}s."})
                return
            if settings["global_read_only"] and not client.is_admin:
                self._send_safe(client, {"type": "error", "text": "Server is currently in global read-only mode."})
                return
            try:
                res = db.edit_conv_message(
                    msg_id,
                    client.user_id,
                    None,
                    int(settings["edit_window_minutes"]),
                    new_envelope=env,
                    new_key_id=env["sender_key_id"],
                )
            except ValueError as exc:
                self._send_safe(client, {"type": "error", "text": str(exc)})
                return
            v1_ev = {
                "type": "msg_edited",
                "id": res["id"],
                "conversation_id": res["conversation_id"],
                "e2ee": True,
                "envelope": res["envelope"],
                "text": None,
                "edited_at": res["edited_at"],
            }
            v2_ev = {
                **v1_ev,
                "type": "message:edited",
                "message_id": res["id"],
                "content": None,
            }
            for m_uid in db.get_conversation_member_ids(res["conversation_id"]):
                self.send_to_user_protocol(m_uid, v1_ev, v2_ev)
            return

        raw_txt = msg.get("text") if msg.get("text") is not None else msg.get("content", "")
        text = str(raw_txt or "").strip()
        if not text:
            self._send_safe(client, {"type": "error", "text": "Edited message cannot be empty."})
            return
        max_len = int(settings["max_message_length"])
        if len(text) > max_len:
            self._send_safe(client, {"type": "error", "text": f"Message too long (max {max_len} chars)."})
            return

        mute = db.get_mute(client.nickname)
        if mute is not None:
            rem = max(1, mute["until_ts"] - int(time.time()))
            self._send_safe(client, {"type": "error", "text": f"You are muted for {rem}s."})
            return

        if settings["global_read_only"] and not client.is_admin:
            self._send_safe(client, {"type": "error", "text": "Server is currently in global read-only mode."})
            return

        orig_row = db.get_message_by_id(msg_id)
        if orig_row is not None:
            conv_info = db.get_conversation_for_user(int(orig_row["conversation_id"]), client.user_id)
            if conv_info and conv_info["type"] == "group":
                if conv_info.get("announce_only") and conv_info.get("my_role") != "admin" and not client.is_admin:
                    self._send_safe(client, {"type": "error", "text": "Only group admins can send messages in this group."})
                    return
                rmeta = db.get_room_meta(conv_info.get("name", ""))
                if rmeta and rmeta["read_only"] and not client.is_admin:
                    self._send_safe(client, {"type": "error", "text": f"Group '{conv_info['name']}' is read-only."})
                    return

        allowed, text = self._apply_word_filter(client, text)
        if not allowed:
            return

        try:
            res = db.edit_conv_message(
                msg_id,
                client.user_id,
                text,
                int(settings["edit_window_minutes"]),
            )
        except ValueError as exc:
            self._send_safe(client, {"type": "error", "text": str(exc)})
            return

        v1_ev = {
            "type": "msg_edited",
            "id": res["id"],
            "conversation_id": res["conversation_id"],
            "text": res["text"],
            "edited_at": res["edited_at"],
        }
        v2_ev = {
            **v1_ev,
            "type": "message:edited",
            "message_id": res["id"],
            "content": res["text"],
        }
        for m_uid in db.get_conversation_member_ids(res["conversation_id"]):
            self.send_to_user_protocol(m_uid, v1_ev, v2_ev)

    def _handle_msg_delete(self, client: Client, msg: dict[str, Any]) -> None:
        """Delete a message for self ('me') or for everyone ('all')."""
        if client.user_id is None:
            return
        msg_id = msg.get("id") if isinstance(msg.get("id"), int) else msg.get("message_id")
        default_scope = "all" if msg.get("type") == "message:unsend" else "me"
        scope = str(msg.get("scope") or default_scope)
        if not isinstance(msg_id, int) or scope not in {"me", "all"}:
            self._send_safe(client, {"type": "error", "text": "Invalid delete request."})
            return

        if scope == "me":
            try:
                conv_id = db.hide_message_for_user(msg_id, client.user_id)
            except ValueError as exc:
                self._send_safe(client, {"type": "error", "text": str(exc)})
                return
            self.send_to_user_protocol(
                client.user_id,
                {"type": "msg_deleted", "id": msg_id, "conversation_id": conv_id, "scope": "me"},
                {"type": "message:deleted", "id": msg_id, "message_id": msg_id, "conversation_id": conv_id, "scope": "me"},
            )
            return

        settings = db.get_runtime_settings()
        try:
            conv_id = db.delete_message_for_everyone(
                msg_id,
                client.user_id,
                client.nickname,
                client.is_admin,
                int(settings["delete_for_everyone_window_minutes"]),
            )
        except ValueError as exc:
            self._send_safe(client, {"type": "error", "text": str(exc)})
            return

        if client.is_admin:
            db.add_audit(
                client.admin_role or "admin",
                client.nickname,
                "message_delete",
                target=str(msg_id),
                detail=f"conv:{conv_id}",
                ip=client.addr,
            )
        del_ts = int(time.time())
        v1_ev = {"type": "msg_deleted", "id": msg_id, "conversation_id": conv_id, "scope": "all"}
        v2_ev = {
            "type": "message:unsent",
            "id": msg_id,
            "message_id": msg_id,
            "conversation_id": conv_id,
            "scope": "all",
            "deleted_for_all_at": del_ts,
            "deleted_by": client.nickname,
        }
        for m_uid in db.get_conversation_member_ids(conv_id):
            self.send_to_user_protocol(m_uid, v1_ev, v2_ev)

    def _handle_msg_react(self, client: Client, msg: dict[str, Any]) -> None:
        """Toggle or replace a reaction emoji on a message."""
        if client.user_id is None:
            return
        msg_id = msg.get("id") if isinstance(msg.get("id"), int) else msg.get("message_id")
        emoji = str(msg.get("emoji") or "")
        if not isinstance(msg_id, int):
            self._send_safe(client, {"type": "error", "text": "Invalid message id."})
            return
        try:
            conv_id, counts = db.toggle_message_reaction(msg_id, client.user_id, emoji)
        except ValueError as exc:
            self._send_safe(client, {"type": "error", "text": str(exc)})
            return

        for m_uid in db.get_conversation_member_ids(conv_id):
            rdata = db.get_message_reactions(msg_id, viewer_id=m_uid)
            v1_ev = {
                "type": "reaction_update",
                "id": msg_id,
                "conversation_id": conv_id,
                "counts": counts,
                "mine": rdata["mine"],
                "details": rdata["details"],
            }
            v2_ev = {
                **v1_ev,
                "type": "reaction:update",
                "message_id": msg_id,
            }
            self.send_to_user_protocol(m_uid, v1_ev, v2_ev)

    def _handle_message_pin(self, client: Client, msg: dict[str, Any]) -> None:
        """Pin or unpin a message in a conversation and broadcast."""
        if client.user_id is None:
            return
        conv_id = msg.get("conversation_id")
        msg_id = msg.get("message_id") if isinstance(msg.get("message_id"), int) else msg.get("id")
        pinned = bool(msg.get("pinned", True))
        if not isinstance(conv_id, int) or not isinstance(msg_id, int):
            self._send_safe(client, {"type": "error", "text": "Invalid conversation_id or message_id."})
            return
        try:
            res = db.pin_conv_message(conv_id, msg_id, client.user_id, pinned=pinned)
        except ValueError as exc:
            self._send_safe(client, {"type": "error", "text": str(exc)})
            return
        ev = {"type": "message:pinned", **res}
        for m_uid in db.get_conversation_member_ids(conv_id):
            self.send_to_user_protocol(m_uid, ev, ev)

    # --- Step 6: WebRTC 1:1 & Group Call Signaling Engine ---

    @staticmethod
    def _format_call_summary(call_type: str, status: str, duration_sec: int) -> str:
        ct_lbl = "Video call" if call_type == "video" else "Audio call"
        if status == "missed":
            return f"Missed {ct_lbl.lower()}"
        if status == "declined":
            return f"Declined {ct_lbl.lower()}"
        dur = max(0, int(duration_sec or 0))
        if dur >= 3600:
            h, rem = divmod(dur, 3600)
            m, s = divmod(rem, 60)
            return f"{ct_lbl} · {h}h {m}m"
        if dur >= 60:
            m, s = divmod(dur, 60)
            return f"{ct_lbl} · {m}m {s:02d}s"
        return f"{ct_lbl} · {dur}s"

    @staticmethod
    def _build_peer_cards(user_ids: list[int]) -> dict[str, dict[str, Any]]:
        users_map = db._batch_users_map(user_ids)
        out: dict[str, dict[str, Any]] = {}
        for uid in user_ids:
            u = users_map.get(uid)
            if u is None:
                continue
            out[str(uid)] = {
                "id": int(u["id"]),
                "username": u["username"],
                "display_name": u["display_name"] or u["username"],
                "avatar_color": int(u["avatar_color"] or 0),
                "avatar_data": u["avatar_data"],
            }
        return out

    def _finalize_call_and_emit(
        self,
        call_snapshot: dict[str, Any],
        final_status: str,
        ended_by: int | None = None,
    ) -> None:
        call_id = int(call_snapshot["id"])
        conv_id = int(call_snapshot["conversation_id"])
        init_id = int(call_snapshot["initiator_id"])
        call_type = str(call_snapshot["call_type"])
        invited = set(call_snapshot["invited"])

        rec = db.finalize_call_record(call_id, final_status)
        dur = int(rec["duration_sec"]) if rec else 0
        st = str(rec["status"]) if rec else final_status
        ended_ev = {
            "type": "call:ended",
            "call_id": call_id,
            "conversation_id": conv_id,
            "call_type": call_type,
            "status": st,
            "duration_sec": dur,
            "ended_by": ended_by,
            "ended_at": int(rec["ended_at"]) if (rec and rec.get("ended_at") is not None) else int(time.time()),
        }
        for m_uid in invited:
            self.send_to_user_protocol(m_uid, ended_ev, ended_ev)

        summary_txt = self._format_call_summary(call_type, st, dur)
        meta = {
            "call_id": call_id,
            "call_type": call_type,
            "status": st,
            "duration_sec": dur,
            "initiator_id": init_id,
        }
        try:
            saved_msg, is_dup = db.save_conv_message(
                conv_id,
                init_id,
                f"call-{call_id}",
                summary_txt,
                kind="call",
                metadata=meta,
            )
            if not is_dup:
                v1_p = self._format_msg_new(saved_msg)
                v2_p = self._as_v2_msg_new(v1_p)
                for m_uid in invited:
                    delivered = self.send_to_user_protocol(m_uid, v1_p, v2_p)
                    if m_uid != init_id and delivered:
                        db.mark_message_delivered(int(saved_msg["id"]), m_uid)
        except Exception as exc:
            log_app("WARN", f"Failed to persist call log message for call {call_id}: {exc}")

    def _reap_ringing_calls(self) -> None:
        """Auto-timeout unanswered ringing calls as 'missed'."""
        now = time.time()
        expired: list[dict[str, Any]] = []
        with self._lock:
            for cid in list(self._active_calls.keys()):
                call = self._active_calls[cid]
                if call["status"] == "ringing" and (now - call["started_at"]) >= CALL_RING_TIMEOUT_SECONDS:
                    expired.append(self._active_calls.pop(cid))
        for snap in expired:
            self._finalize_call_and_emit(snap, "missed", ended_by=None)

    def _handle_call_user_disconnected(self, user_id: int) -> None:
        """Cleanly remove a disconnected user from active/ringing calls so no zombie calls remain."""
        to_finalize: list[tuple[dict[str, Any], str]] = []
        to_notify_left: list[dict[str, Any]] = []
        with self._lock:
            for cid in list(self._active_calls.keys()):
                call = self._active_calls[cid]
                if user_id not in call["participants"]:
                    continue
                call["participants"].discard(user_id)
                call["media_states"].pop(user_id, None)
                if call["status"] == "ringing" and user_id == call["initiator_id"]:
                    snap = self._active_calls.pop(cid)
                    to_finalize.append((snap, "missed"))
                elif call["status"] == "ongoing" and len(call["participants"]) < 2:
                    snap = self._active_calls.pop(cid)
                    to_finalize.append((snap, "ended"))
                elif call["status"] == "ongoing":
                    to_notify_left.append(
                        {
                            "call_id": cid,
                            "conversation_id": call["conversation_id"],
                            "user_id": user_id,
                            "participants": sorted(call["participants"]),
                        }
                    )
        for snap, status in to_finalize:
            self._finalize_call_and_emit(snap, status, ended_by=user_id)
        for left_ev in to_notify_left:
            payload = {"type": "call:participant_left", **left_ev}
            for peer_id in left_ev["participants"]:
                self.send_to_user_protocol(peer_id, payload, payload)

    def _handle_call_event(self, client: Client, msg: dict[str, Any]) -> None:
        if client.user_id is None:
            self._send_safe(client, {"type": "error", "text": "Authentication required."})
            return
        uid = client.user_id
        mtype = msg.get("type")

        if mtype == "call:invite":
            conv_id = msg.get("conversation_id")
            if not isinstance(conv_id, int):
                self._send_safe(client, {"type": "error", "text": "Invalid conversation_id."})
                return
            if not db.is_conversation_member(conv_id, uid):
                self._send_safe(client, {"type": "error", "text": "Conversation not found."})
                return
            conv_info = db.get_conversation_for_user(conv_id, uid)
            conv_type = conv_info["type"] if conv_info else "group"
            member_ids = db.get_conversation_member_ids(conv_id)
            if conv_type == "dm":
                other_id = next((m for m in member_ids if m != uid), None)
                if other_id is not None and db._is_blocked_between(uid, other_id):
                    self._send_safe(client, {"type": "error", "text": "Cannot call a blocked user."})
                    return

            call_type = "video" if str(msg.get("call_type") or "").strip().lower() == "video" else "audio"
            rec = db.create_call_record(conv_id, uid, call_type)
            call_id = int(rec["id"])
            peer_cards = self._build_peer_cards(member_ids)
            conv_title = (conv_info.get("name") or "Group") if conv_type == "group" else (
                peer_cards.get(str(uid), {}).get("display_name") or "Call"
            )
            init_media = {"audio_muted": False, "video_enabled": call_type == "video", "screen_sharing": False}
            with self._lock:
                self._active_calls[call_id] = {
                    "id": call_id,
                    "conversation_id": conv_id,
                    "conv_type": conv_type,
                    "initiator_id": uid,
                    "call_type": call_type,
                    "status": "ringing",
                    "started_at": time.time(),
                    "answered_at": None,
                    "participants": {uid},
                    "invited": set(member_ids),
                    "rejected": set(),
                    "media_states": {uid: init_media},
                }

            created_ev = {
                "type": "call:created",
                "call_id": call_id,
                "conversation_id": conv_id,
                "conv_type": conv_type,
                "call_type": call_type,
                "status": "ringing",
                "initiator_id": uid,
                "conv_title": conv_title,
                "participants": [uid],
                "peer_cards": peer_cards,
                "media_states": {str(uid): init_media},
            }
            self._send_safe(client, created_ev)

            invite_ev = {
                "type": "call:invite",
                "call_id": call_id,
                "conversation_id": conv_id,
                "conv_type": conv_type,
                "call_type": call_type,
                "initiator_id": uid,
                "caller": peer_cards.get(str(uid)),
                "conv_title": conv_title,
                "peer_cards": peer_cards,
            }
            for m_uid in member_ids:
                if m_uid == uid:
                    continue
                if conv_type == "dm" and db._is_blocked_between(uid, m_uid):
                    continue
                self.send_to_user_protocol(m_uid, invite_ev, invite_ev)
            return

        call_id = msg.get("call_id")
        if not isinstance(call_id, int):
            self._send_safe(client, {"type": "error", "text": "Invalid call_id."})
            return

        if mtype == "call:accept":
            accept_type = "video" if str(msg.get("call_type") or "").strip().lower() == "video" else None
            with self._lock:
                call = self._active_calls.get(call_id)
                if call is None or uid not in call["invited"]:
                    self._send_safe(client, {"type": "error", "text": "Call not active or unauthorized."})
                    return
                if call["status"] == "ringing":
                    call["status"] = "ongoing"
                    call["answered_at"] = int(time.time())
                call["participants"].add(uid)
                call["rejected"].discard(uid)
                eff_video = (accept_type == "video") if accept_type else (call["call_type"] == "video")
                call["media_states"][uid] = {
                    "audio_muted": False,
                    "video_enabled": eff_video,
                    "screen_sharing": False,
                }
                participants = sorted(call["participants"])
                invited_list = sorted(call["invited"])
                media_copy = {str(k): dict(v) for k, v in call["media_states"].items()}
                conv_id = call["conversation_id"]
                conv_type = call["conv_type"]
                call_type = call["call_type"]
                answered_at = call["answered_at"]

            db.mark_call_ongoing(call_id)
            peer_cards = self._build_peer_cards(invited_list)
            ev = {
                "type": "call:accepted",
                "call_id": call_id,
                "conversation_id": conv_id,
                "conv_type": conv_type,
                "call_type": call_type,
                "user_id": uid,
                "answered_at": answered_at,
                "participants": participants,
                "peer_cards": peer_cards,
                "media_states": media_copy,
            }
            for p_uid in participants:
                self.send_to_user_protocol(p_uid, ev, ev)
            return

        if mtype == "call:reject":
            reason = str(msg.get("reason") or "declined")[:60]
            finalize_snap: dict[str, Any] | None = None
            notify_init: tuple[int, dict[str, Any]] | None = None
            with self._lock:
                call = self._active_calls.get(call_id)
                if call is None or uid not in call["invited"]:
                    self._send_safe(client, {"type": "error", "text": "Call not active or unauthorized."})
                    return
                if call["conv_type"] == "dm":
                    finalize_snap = self._active_calls.pop(call_id)
                else:
                    call["rejected"].add(uid)
                    call["participants"].discard(uid)
                    call["media_states"].pop(uid, None)
                    others = call["invited"] - {call["initiator_id"]}
                    if call["status"] == "ringing" and others and others.issubset(call["rejected"]):
                        finalize_snap = self._active_calls.pop(call_id)
                    else:
                        notify_init = (
                            call["initiator_id"],
                            {
                                "type": "call:rejected",
                                "call_id": call_id,
                                "conversation_id": call["conversation_id"],
                                "user_id": uid,
                                "reason": reason,
                            },
                        )
            if finalize_snap is not None:
                self._finalize_call_and_emit(finalize_snap, "declined", ended_by=uid)
            elif notify_init is not None:
                init_uid, rej_ev = notify_init
                self.send_to_user_protocol(init_uid, rej_ev, rej_ev)
            return

        if mtype == "call:end":
            finalize_pair: tuple[dict[str, Any], str] | None = None
            left_ev: dict[str, Any] | None = None
            remaining: list[int] = []
            with self._lock:
                call = self._active_calls.get(call_id)
                if call is None or uid not in call["invited"]:
                    return
                call["participants"].discard(uid)
                call["media_states"].pop(uid, None)
                if call["status"] == "ringing" and uid == call["initiator_id"]:
                    finalize_pair = (self._active_calls.pop(call_id), "missed")
                elif call["status"] == "ringing" and call["conv_type"] == "dm":
                    finalize_pair = (self._active_calls.pop(call_id), "declined")
                elif call["status"] == "ongoing" and len(call["participants"]) < 2:
                    finalize_pair = (self._active_calls.pop(call_id), "ended")
                elif call["status"] == "ongoing":
                    remaining = sorted(call["participants"])
                    left_ev = {
                        "type": "call:participant_left",
                        "call_id": call_id,
                        "conversation_id": call["conversation_id"],
                        "user_id": uid,
                        "participants": remaining,
                    }
            if finalize_pair is not None:
                self._finalize_call_and_emit(finalize_pair[0], finalize_pair[1], ended_by=uid)
            elif left_ev is not None:
                for p_uid in remaining:
                    self.send_to_user_protocol(p_uid, left_ev, left_ev)
            return

        if mtype in {"call:sdp", "call:ice"}:
            target_uid = msg.get("target_user_id")
            if not isinstance(target_uid, int) or target_uid == uid:
                self._send_safe(client, {"type": "error", "text": "Invalid target_user_id."})
                return
            with self._lock:
                call = self._active_calls.get(call_id)
                if call is None or uid not in call["participants"] or target_uid not in call["participants"]:
                    self._send_safe(client, {"type": "error", "text": "Cannot relay signaling to non-participant."})
                    return
            if mtype == "call:sdp":
                sdp = msg.get("sdp")
                if not isinstance(sdp, dict) or not sdp.get("type"):
                    self._send_safe(client, {"type": "error", "text": "Invalid SDP payload."})
                    return
                relay = {
                    "type": "call:sdp",
                    "call_id": call_id,
                    "from_user_id": uid,
                    "target_user_id": target_uid,
                    "sdp": sdp,
                }
            else:
                candidate = msg.get("candidate")
                if not isinstance(candidate, dict):
                    self._send_safe(client, {"type": "error", "text": "Invalid ICE candidate."})
                    return
                relay = {
                    "type": "call:ice",
                    "call_id": call_id,
                    "from_user_id": uid,
                    "target_user_id": target_uid,
                    "candidate": candidate,
                }
            self.send_to_user_protocol(target_uid, relay, relay)
            return

        if mtype == "call:media_state":
            state = {
                "audio_muted": bool(msg.get("audio_muted", False)),
                "video_enabled": bool(msg.get("video_enabled", False)),
                "screen_sharing": bool(msg.get("screen_sharing", False)),
            }
            with self._lock:
                call = self._active_calls.get(call_id)
                if call is None or uid not in call["participants"]:
                    self._send_safe(client, {"type": "error", "text": "Not an active participant in this call."})
                    return
                call["media_states"][uid] = state
                targets = [p for p in call["participants"] if p != uid]
            ev = {
                "type": "call:media_state",
                "call_id": call_id,
                "user_id": uid,
                **state,
            }
            for p_uid in targets:
                self.send_to_user_protocol(p_uid, ev, ev)
            return

    def emit_screenshot_alert(self, conversation_id: int, user_id: int) -> dict[str, Any] | None:
        """Persist and broadcast a screenshot detection system warning when ephemeral mode is active."""
        conv = db.get_conversation_for_user(conversation_id, user_id)
        if conv is None:
            return None
        if not (conv.get("vanish_mode") or conv.get("disappearing_sec")):
            return None
        u = db.get_user_by_id(user_id)
        dname = (u.get("display_name") or u.get("username")) if u else "Someone"
        txt = f"⚠️ {dname} took a screenshot!"
        cmid = f"shot-{conversation_id}-{user_id}-{int(time.time() * 1000)}"
        saved, is_dup = db.save_conv_message(
            conversation_id,
            user_id,
            cmid,
            txt,
            kind="system",
            metadata={"screenshot_alert": True, "actor_id": user_id},
        )
        if not is_dup:
            v1_p = self._format_msg_new(saved)
            v2_p = self._as_v2_msg_new(v1_p)
            for m_uid in db.get_conversation_member_ids(conversation_id):
                self.send_to_user_protocol(m_uid, v1_p, v2_p)
            return v1_p
        return None

    def _handle_ephemeral_event(self, client: Client, msg: dict[str, Any]) -> None:
        if client.user_id is None:
            return
        conv_id = msg.get("conversation_id")
        if not isinstance(conv_id, int):
            self._send_safe(client, {"type": "error", "text": "Invalid conversation_id."})
            return
        uid = client.user_id
        if not db.is_conversation_member(conv_id, uid):
            self._send_safe(client, {"type": "error", "text": "Conversation not found."})
            return
        mtype = msg.get("type")
        if mtype == "vanish:clear":
            deleted_ids = db.clear_seen_vanish_messages(conv_id, uid, clear_all_vanish=False)
            if deleted_ids:
                ev = {"type": "vanish:cleared", "conversation_id": conv_id, "message_ids": deleted_ids}
                for m_uid in db.get_conversation_member_ids(conv_id):
                    self.send_to_user_protocol(m_uid, ev, ev)
            return
        if mtype == "ephemeral:screenshot":
            self.emit_screenshot_alert(conv_id, uid)
            return

    def disconnect_device(self, user_id: int, device_id: int) -> int:
        """Send device:revoked and disconnect all active sockets bound to (user_id, device_id)."""
        with self._lock:
            targets = [
                c
                for c in self._user_clients.get(user_id, [])
                if c.device_id is not None and int(c.device_id) == int(device_id)
            ]
        for c in targets:
            self._send_safe(c, {"type": "device:revoked", "device_id": int(device_id)})
            self.remove_client(c, reason="device revoked")
            c.close()
        return len(targets)

    def disconnect_all(self, reason: str = "Disconnected by admin") -> int:
        """Disconnect every currently connected chat client."""
        with self._lock:
            clients = list(self._clients.values())
        for c in clients:
            self._send_safe(c, {"type": "error", "text": reason})
            self.remove_client(c, reason=reason)
            c.close()
        return len(clients)


# Shared singleton hub used by both the TCP server and FastAPI WebSocket routes
hub = ChatHub()

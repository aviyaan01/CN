"""JSON line-delimited protocol and TCP framing buffer for NetChat.

Every message is a single-line JSON object terminated by '\\n' and encoded
as UTF-8. LineBuffer reassembles TCP byte chunks into complete lines before
decoding UTF-8 so multi-byte characters (such as Bangla) are never split.
"""

import json
from typing import Any
import zlib

KNOWN_TYPES: frozenset[str] = frozenset(
    {
        "hello",
        "key",
        "login",
        "session",
        "ready",
        "msg_send",
        "msg_new",
        "msg_ack",
        "msg_edit",
        "msg_edited",
        "msg_delete",
        "msg_deleted",
        "msg_react",
        "reaction_update",
        "receipt",
        "presence",
        "typing",
        "message:send",
        "message:new",
        "message:ack",
        "message:delivered",
        "message:read",
        "message:edit",
        "message:edited",
        "message:delete",
        "message:unsend",
        "message:deleted",
        "message:unsent",
        "message:pin",
        "message:pinned",
        "reaction:toggle",
        "reaction:update",
        "presence:update",
        "typing:start",
        "typing:stop",
        "contact_updated",
        "block_updated",
        "conversation_updated",
        "conversation:updated",
        "conversation:member_updated",
        "relationship:updated",
        "poll:updated",
        "call:invite",
        "call:created",
        "call:accept",
        "call:accepted",
        "call:reject",
        "call:rejected",
        "call:end",
        "call:ended",
        "call:participant_left",
        "call:sdp",
        "call:ice",
        "call:media_state",
        "note:updated",
        "story:new",
        "conversation:ephemeral_updated",
        "conversation:preferences_updated",
        "device:revoked",
        "vanish:clear",
        "vanish:cleared",
        "ephemeral:screenshot",
        "member_added",
        "member_removed",
        "key_changed",
        "chat",
        "join",
        "leave",
        "auth",
        "cmd",
        "file_start",
        "file_chunk",
        "file_ack",
        "file_end",
        "error",
        "users",
        "ping",
        "pong",
    }
)


class ProtocolError(Exception):
    """Raised when a received message violates the NetChat JSON protocol."""


def crc32_of(text: str) -> int:
    """Compute unsigned 32-bit CRC32 checksum of a UTF-8 string."""
    return zlib.crc32(text.encode("utf-8")) & 0xFFFFFFFF


def build(msg_type: str, **fields: Any) -> str:
    """Serialize a protocol message as a single JSON line ending with '\\n'."""
    if msg_type not in KNOWN_TYPES:
        raise ProtocolError(f"Unknown message type: {msg_type!r}")
    payload = {"type": msg_type, **fields}
    # ensure_ascii=False keeps Bangla and emoji readable on the wire
    return json.dumps(payload, ensure_ascii=False) + "\n"


def parse(line: str) -> dict[str, Any]:
    """Parse one JSON line and validate that it has a known 'type' field."""
    try:
        data = json.loads(line)
    except json.JSONDecodeError as exc:
        raise ProtocolError(f"Invalid JSON: {exc.msg}") from exc

    if not isinstance(data, dict):
        raise ProtocolError("Message must be a JSON object")

    msg_type = data.get("type")
    if not isinstance(msg_type, str) or not msg_type:
        raise ProtocolError("Missing 'type' field")

    if msg_type not in KNOWN_TYPES:
        raise ProtocolError(f"Unknown message type: {msg_type!r}")

    return data


class LineBuffer:
    """Accumulates raw TCP bytes and yields complete UTF-8 lines split on '\\n'."""

    def __init__(self, max_line_bytes: int = 65536) -> None:
        self.max_line_bytes = max_line_bytes
        self._buf = bytearray()

    def feed(self, data: bytes) -> list[str]:
        """Append bytes and return any complete UTF-8 lines found so far."""
        self._buf.extend(data)
        lines: list[str] = []

        while b"\n" in self._buf:
            newline_idx = self._buf.index(b"\n")
            if newline_idx > self.max_line_bytes:
                self._buf.clear()
                raise ProtocolError(
                    f"Line exceeds maximum length of {self.max_line_bytes} bytes"
                )

            raw_line = bytes(self._buf[:newline_idx]).rstrip(b"\r")
            del self._buf[: newline_idx + 1]

            # Decode only after the full line is framed so multi-byte chars stay intact
            text = raw_line.decode("utf-8", errors="replace")
            if text:
                lines.append(text)

        if len(self._buf) > self.max_line_bytes:
            self._buf.clear()
            raise ProtocolError(
                f"Line exceeds maximum length of {self.max_line_bytes} bytes"
            )

        return lines

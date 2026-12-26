"""Centralized application-layer Row-Level Security (RLS) authorization guards.

All non-member / non-owner probes fail closed with HTTP 404 (avoiding resource
existence leaks across tenants/users) or HTTP 403 when membership is valid but
the caller lacks the required ownership role (e.g. editing another user's message).
"""

from typing import Any

from fastapi import HTTPException

from app import db


def require_conv_member(conv_id: int, user_id: int) -> None:
    """Ensure `user_id` is a verified member of `conv_id`, else raise 404."""
    if not db.is_conversation_member(int(conv_id), int(user_id)):
        raise HTTPException(status_code=404, detail="Conversation not found")


def require_message_access(
    msg_id: int,
    user_id: int,
    *,
    require_sender: bool = False,
) -> dict[str, Any]:
    """Return message dict only if caller is in its conversation (and optionally sender)."""
    orig = db.get_message_by_id(int(msg_id))
    if orig is None or not db.is_conversation_member(int(orig["conversation_id"]), int(user_id)):
        raise HTTPException(status_code=404, detail="Message not found")
    if require_sender and int(orig["sender_id"]) != int(user_id):
        raise HTTPException(status_code=403, detail="You can only modify your own messages.")
    return orig


def require_file_access(file_id: str, user_id: int) -> dict[str, Any]:
    """Enforce strict file RLS: conversation member, or uploader owner if unlinked."""
    if not file_id or not file_id.isalnum():
        raise HTTPException(status_code=404, detail="File not found")
    row = db.get_file_record(file_id)
    if row is None or row.get("deleted_at") is not None:
        raise HTTPException(status_code=404, detail="File not found")
    conv_id = row.get("conversation_id")
    uid = int(user_id)
    if conv_id is not None:
        if not db.is_conversation_member(int(conv_id), uid):
            raise HTTPException(status_code=404, detail="File not found")
    else:
        uploader_id = row.get("uploader_id")
        if uploader_id is None or int(uploader_id) != uid:
            raise HTTPException(status_code=404, detail="File not found")
    return row

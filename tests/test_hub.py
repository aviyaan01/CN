"""Unit tests for app.hub.ChatHub with fake Client objects."""

import pytest

from app import db
from app.config import ADMIN_PASSWORD
from app.hub import ChatHub, Client


def _make_fake(nick: str):
    inbox = []
    closed = [False]

    def send(msg):
        inbox.append(msg)

    def close():
        closed[0] = True

    client = Client(nickname=nick, kind="tcp", addr="127.0.0.1:9999", send=send, close=close)
    return client, inbox, closed


@pytest.fixture
def isolated_hub(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "hub_test.db"))
    db.init_db()
    return ChatHub()


def test_room_isolation_and_private_messages(isolated_hub):
    hub = isolated_hub
    alice, inbox_a, _ = _make_fake("Alice")
    bob, inbox_b, _ = _make_fake("Bob")
    charlie, inbox_c, _ = _make_fake("Charlie")

    hub.add_client(alice)
    hub.add_client(bob)
    hub.add_client(charlie)
    hub.join_room(charlie, "study")

    inbox_a.clear()
    inbox_b.clear()
    inbox_c.clear()

    # Room broadcast goes only to #general (Alice, Bob), not #study (Charlie)
    hub.handle_message(alice, {"type": "chat", "text": "hi general"})
    assert any(m.get("text") == "hi general" for m in inbox_b)
    assert not any(m.get("text") == "hi general" for m in inbox_c)

    # Private message goes only to sender and target
    inbox_a.clear()
    inbox_b.clear()
    hub.handle_message(alice, {"type": "chat", "text": "/msg Bob secret"})
    assert any(m.get("private") and m.get("text") == "secret" for m in inbox_a)
    assert any(m.get("private") and m.get("text") == "secret" for m in inbox_b)
    assert not any(m.get("text") == "secret" for m in inbox_c)


def test_duplicate_nickname_refused(isolated_hub):
    hub = isolated_hub
    a1, _, _ = _make_fake("Alice")
    a2, _, _ = _make_fake("Alice")
    hub.add_client(a1)
    with pytest.raises(ValueError):
        hub.add_client(a2)


def test_non_admin_kick_refused_and_admin_kick_works(isolated_hub):
    hub = isolated_hub
    alice, inbox_a, _ = _make_fake("Alice")
    bob, inbox_b, closed_b = _make_fake("Bob")
    hub.add_client(alice)
    hub.add_client(bob)

    # Non-admin kick refused
    inbox_a.clear()
    hub.handle_message(alice, {"type": "cmd", "name": "kick", "target": "Bob"})
    assert any(
        m.get("type") == "error" and "only be executed by admin" in m.get("text", "")
        for m in inbox_a
    )
    assert not closed_b[0]

    # Authenticate Alice as admin and kick Bob
    hub.handle_message(alice, {"type": "auth", "password": ADMIN_PASSWORD})
    hub.handle_message(alice, {"type": "cmd", "name": "kick", "target": "Bob"})
    assert closed_b[0]
    assert any("kicked by admin" in m.get("text", "") for m in inbox_b)
    assert "Bob" not in hub.list_users()


def test_banned_nickname_refused(isolated_hub):
    hub = isolated_hub
    admin, _, _ = _make_fake("Admin")
    victim, _, closed_v = _make_fake("BadUser")
    hub.add_client(admin)
    hub.add_client(victim)
    hub.handle_message(admin, {"type": "auth", "password": ADMIN_PASSWORD})
    hub.handle_message(admin, {"type": "cmd", "name": "ban", "target": "BadUser"})
    assert closed_v[0]

    rejoin, _, _ = _make_fake("baduser")
    with pytest.raises(ValueError, match="banned"):
        hub.add_client(rejoin)

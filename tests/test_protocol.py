"""Unit tests for app.protocol (JSON build, parse, and LineBuffer framing)."""

import pytest

from app.protocol import LineBuffer, ProtocolError, build, parse


def test_build_and_parse_bangla():
    wire = build("chat", text="বাংলা টেক্সট")
    assert wire.endswith("\n")
    assert "বাংলা টেক্সট" in wire
    parsed = parse(wire)
    assert parsed["type"] == "chat"
    assert parsed["text"] == "বাংলা টেক্সট"


@pytest.mark.parametrize(
    "bad_line",
    [
        "{not-json",
        "[]",
        "{}",
        '{"type": ""}',
        '{"type": "unknown_type"}',
    ],
)
def test_parse_rejects_invalid_messages(bad_line):
    with pytest.raises(ProtocolError):
        parse(bad_line)


def test_line_buffer_two_messages_in_one_chunk():
    lb = LineBuffer()
    chunk = (build("ping", id=1) + build("pong", id=1)).encode("utf-8")
    lines = lb.feed(chunk)
    assert len(lines) == 2
    assert parse(lines[0])["type"] == "ping"
    assert parse(lines[1])["type"] == "pong"


def test_line_buffer_message_split_across_chunks():
    lb = LineBuffer()
    raw = build("chat", text="hello world").encode("utf-8")
    assert lb.feed(raw[:5]) == []
    assert lb.feed(raw[5:12]) == []
    lines = lb.feed(raw[12:])
    assert len(lines) == 1
    assert parse(lines[0])["text"] == "hello world"


def test_line_buffer_bangla_char_split_across_chunks():
    lb = LineBuffer()
    raw = build("chat", text="ব").encode("utf-8")
    # 'ব' in UTF-8 is 3 bytes (\xe0\xa6\xac); split right in the middle
    split_idx = raw.index(b"\xe0") + 2
    assert lb.feed(raw[:split_idx]) == []
    lines = lb.feed(raw[split_idx:])
    assert len(lines) == 1
    assert parse(lines[0])["text"] == "ব"

"""Unit tests for CRC32 checksum helper."""

from app.protocol import crc32_of


def test_crc32_matches_for_same_text():
    assert crc32_of("Hello বাংলা 👋") == crc32_of("Hello বাংলা 👋")


def test_crc32_differs_after_change():
    assert crc32_of("Hello") != crc32_of("hello")
    assert crc32_of("বাংলা") != crc32_of("বাংল")

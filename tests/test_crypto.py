"""Unit tests for app.crypto (RSA-OAEP key exchange and AES-256-GCM)."""

import base64
import os

import pytest

from app.crypto import (
    aes_decrypt,
    aes_encrypt,
    load_or_create_server_key,
    rsa_decrypt_key,
    rsa_encrypt_key,
)


def test_aes_gcm_round_trip_and_unique_nonces():
    key = os.urandom(32)
    text = "গোপন বাংলা বার্তা 🔒"
    t1 = aes_encrypt(key, text)
    t2 = aes_encrypt(key, text)
    assert t1 != t2
    assert aes_decrypt(key, t1) == text
    assert aes_decrypt(key, t2) == text


def test_tampered_ciphertext_fails():
    key = os.urandom(32)
    token = aes_encrypt(key, "hello")
    raw = bytearray(base64.b64decode(token))
    raw[-1] ^= 0xFF
    tampered = base64.b64encode(bytes(raw)).decode("ascii")
    with pytest.raises(Exception):
        aes_decrypt(key, tampered)


def test_rsa_oaep_key_wrap_round_trip():
    _, pub_pem = load_or_create_server_key()
    aes_key = os.urandom(32)
    wrapped = rsa_encrypt_key(pub_pem, aes_key)
    unwrapped = rsa_decrypt_key(wrapped)
    assert unwrapped == aes_key

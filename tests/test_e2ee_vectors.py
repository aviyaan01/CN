"""Deterministic E2EE interop test vectors shared between Python and browser WebCrypto (Phase B).

The exact same fixed keys, nonce, AAD, and expected hex/base64 outputs are verified in
static/tests/e2ee-test.html so Python TCP clients and browser clients are guaranteed interoperable.
"""

import base64
import json

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import serialization
import pytest

from clients.tcp_client import (
    DmRatchetSession,
    e2ee_build_aad,
    e2ee_decrypt,
    e2ee_derive_root_and_chains,
    e2ee_encrypt,
    e2ee_kdf_step,
    e2ee_key_id,
    e2ee_load_or_create_key,
    e2ee_public_spki_b64,
    e2ee_safety_number,
)

# Fixed P-256 test keys (identical to static/tests/e2ee-test.html)
VEC_PKCS8_A = "MIGHAgEAMBMGByqGSM49AgEGCCqGSM49AwEHBG0wawIBAQQgERERERERERERERERERERERERERERERERERERERERERGhRANCAAQCF+YX8LZEOSgnj5aZnmmiOk8sFSvfbWzfZuW4AoLU7RlKfevLl3EtLdo8qFqodlpW9F/HWFmWUvKJfGUwbleU"
VEC_PKCS8_B = "MIGHAgEAMBMGByqGSM49AgEGCCqGSM49AwEHBG0wawIBAQQgIiIiIiIiIiIiIiIiIiIiIiIiIiIiIiIiIiIiIiIiIiKhRANCAATWWpOXfKo9GwgYUv9Xp55GXxZgV3MEuurVBd06SFic81AYXolTct9iIeo6E3VX5HP922dV8FvVB8PFM/zpyRKF"
VEC_SPKI_A = "MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAEAhfmF/C2RDkoJ4+WmZ5pojpPLBUr321s32bluAKC1O0ZSn3ry5dxLS3aPKhaqHZaVvRfx1hZllLyiXxlMG5XlA=="
VEC_SPKI_B = "MFkwEwYHKoZIzj0CAQYIKoZIzj0DAQcDQgAE1lqTl3yqPRsIGFL/V6eeRl8WYFdzBLrq1QXdOkhYnPNQGF6JU3LfYiHqOhN1V+Rz/dtnVfBb1QfDxTP86ckShQ=="
VEC_KEY_ID_A = "76805a63a6980c18"
VEC_SAFETY_NUMBER = "78614 18187 56032 82353 16522 65889 83539 55167 50572 19321 80637 89342"
VEC_ROOT_HEX = "3a5d143681cade17caf9d0b1ccb10b6dc87eafb424d8b0540153c46ba9d11459"
VEC_MK0_HEX = "0bb033ce518b231f26f047d07091adb874fadd4f1eb17511b6b1b9806da61469"
VEC_CT0_B64 = "60C4P/iqtMd2ZOOAEAj6Q/HodPwGwim5x3YwxlOlEW10aEQz7KlHonwJIVqrB+MSEZxnMP6qontJPfLofT+Ugf+4Lg=="


def _load_key(pkcs8_b64: str):
    return serialization.load_der_private_key(base64.b64decode(pkcs8_b64), password=None)


def test_fixed_interop_vectors():
    ka = _load_key(VEC_PKCS8_A)
    kb = _load_key(VEC_PKCS8_B)
    assert e2ee_public_spki_b64(ka) == VEC_SPKI_A
    assert e2ee_public_spki_b64(kb) == VEC_SPKI_B
    assert e2ee_key_id(VEC_SPKI_A) == VEC_KEY_ID_A
    assert e2ee_safety_number(VEC_SPKI_A, VEC_SPKI_B) == VEC_SAFETY_NUMBER
    assert e2ee_safety_number(VEC_SPKI_B, VEC_SPKI_A) == VEC_SAFETY_NUMBER

    root_a, chain_a, chain_b = e2ee_derive_root_and_chains(ka, VEC_SPKI_B, 10, 20)
    root_b, chain_b2, chain_a2 = e2ee_derive_root_and_chains(kb, VEC_SPKI_A, 20, 10)
    assert root_a.hex() == VEC_ROOT_HEX
    assert root_a == root_b
    assert chain_a == chain_a2 and chain_b == chain_b2

    mk0, _ck1 = e2ee_kdf_step(chain_a)
    assert mk0.hex() == VEC_MK0_HEX

    pt = json.dumps({"text": "Hello NetChat E2EE!", "reply_preview": None}, separators=(",", ":"))
    aad = e2ee_build_aad(42, 10, 0, "vec-0")
    iv, ct = e2ee_encrypt(mk0, pt, aad, nonce=bytes(range(12)))
    assert base64.b64encode(ct).decode("ascii") == VEC_CT0_B64
    assert e2ee_decrypt(mk0, iv, ct, aad) == pt


def test_ratchet_out_of_order_tamper_and_aad_replay():
    ka = _load_key(VEC_PKCS8_A)
    kb = _load_key(VEC_PKCS8_B)
    alice = DmRatchetSession(ka, 10, VEC_SPKI_B, 20, conv_id=7)
    bob = DmRatchetSession(kb, 20, VEC_SPKI_A, 10, conv_id=7)

    # Send 3 messages, deliver out of order: #2, then #0, then #1
    e0 = alice.encrypt_envelope("m0", "first বাংলা")
    e1 = alice.encrypt_envelope("m1", "second")
    e2 = alice.encrypt_envelope("m2", "third 🔒")

    assert bob.decrypt_envelope(10, "m2", e2)["text"] == "third 🔒"
    assert bob.decrypt_envelope(10, "m0", e0)["text"] == "first বাংলা"
    assert bob.decrypt_envelope(10, "m1", e1)["text"] == "second"

    # Replaying an already-consumed skipped key fails
    with pytest.raises(ValueError):
        bob.decrypt_envelope(10, "m0", e0)

    # Tampered ciphertext fails AES-GCM tag verification
    e3 = alice.encrypt_envelope("m3", "secret")
    raw_ct = bytearray(base64.b64decode(e3["ct"]))
    raw_ct[0] ^= 0xFF
    bad_env = {**e3, "ct": base64.b64encode(bytes(raw_ct)).decode("ascii")}
    with pytest.raises(InvalidTag):
        bob.decrypt_envelope(10, "m3", bad_env)

    # Replay with different AAD (wrong client_msg_id) fails
    e4 = alice.encrypt_envelope("m4", "bound to m4")
    with pytest.raises(InvalidTag):
        bob.decrypt_envelope(10, "m4-replayed", e4)


def test_encrypted_pem_key_storage(tmp_path):
    k1 = e2ee_load_or_create_key("alice", "MySecretPass123", keys_dir=tmp_path)
    pem_file = tmp_path / "client_alice.pem"
    assert pem_file.is_file()
    assert b"ENCRYPTED PRIVATE KEY" in pem_file.read_bytes()
    k2 = e2ee_load_or_create_key("alice", "MySecretPass123", keys_dir=tmp_path)
    assert e2ee_public_spki_b64(k1) == e2ee_public_spki_b64(k2)

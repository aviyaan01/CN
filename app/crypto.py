"""RSA-OAEP key exchange and AES-256-GCM message encryption helpers (Phase 6B-1).

RSA-2048 is used ONLY to securely exchange a client's 32-byte AES key.
Chat messages are encrypted with AES-256-GCM using a fresh 12-byte random
nonce per message.
"""

import base64
import os
from pathlib import Path
import threading

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.config import KEYS_DIR as CONFIG_KEYS_DIR

BASE_DIR = Path(__file__).resolve().parent.parent
KEYS_DIR = (
    Path(CONFIG_KEYS_DIR)
    if Path(CONFIG_KEYS_DIR).is_absolute()
    else BASE_DIR / CONFIG_KEYS_DIR
)
PRIVATE_KEY_PATH = KEYS_DIR / "server_private.pem"

_key_lock = threading.Lock()
_cached_private_key: rsa.RSAPrivateKey | None = None
_cached_public_pem: str | None = None


def load_or_create_server_key() -> tuple[rsa.RSAPrivateKey, str]:
    """Load the RSA-2048 server key from keys/server_private.pem, or create it."""
    global _cached_private_key, _cached_public_pem
    with _key_lock:
        if _cached_private_key is not None and _cached_public_pem is not None:
            return _cached_private_key, _cached_public_pem

        KEYS_DIR.mkdir(parents=True, exist_ok=True)
        if PRIVATE_KEY_PATH.exists():
            pem_bytes = PRIVATE_KEY_PATH.read_bytes()
            private_key = serialization.load_pem_private_key(pem_bytes, password=None)
        else:
            private_key = rsa.generate_private_key(
                public_exponent=65537,
                key_size=2048,
            )
            pem_bytes = private_key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.PKCS8,
                encryption_algorithm=serialization.NoEncryption(),
            )
            PRIVATE_KEY_PATH.write_bytes(pem_bytes)

        public_pem = (
            private_key.public_key()
            .public_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PublicFormat.SubjectPublicKeyInfo,
            )
            .decode("ascii")
        )
        _cached_private_key = private_key
        _cached_public_pem = public_pem
        return private_key, public_pem


def get_public_pem() -> str:
    """Return the server's RSA public key in PEM format."""
    _, public_pem = load_or_create_server_key()
    return public_pem


def rsa_encrypt_key(public_pem: str, aes_key: bytes) -> str:
    """Encrypt a raw AES key with the server's RSA public key (OAEP SHA-256)."""
    pub_key = serialization.load_pem_public_key(public_pem.encode("ascii"))
    encrypted = pub_key.encrypt(
        aes_key,
        padding.OAEP(
            mgf=padding.MGF1(algorithm=hashes.SHA256()),
            algorithm=hashes.SHA256(),
            label=None,
        ),
    )
    return base64.b64encode(encrypted).decode("ascii")


def rsa_decrypt_key(enc_key_b64: str) -> bytes:
    """Decrypt a base64 RSA-OAEP SHA-256 wrapped AES-256 key."""
    private_key, _ = load_or_create_server_key()
    ciphertext = base64.b64decode(enc_key_b64, validate=True)
    aes_key = private_key.decrypt(
        ciphertext,
        padding.OAEP(
            mgf=padding.MGF1(algorithm=hashes.SHA256()),
            algorithm=hashes.SHA256(),
            label=None,
        ),
    )
    if len(aes_key) != 32:
        raise ValueError(f"Expected 32-byte AES-256 key, got {len(aes_key)} bytes")
    return aes_key


def aes_encrypt(key: bytes, plaintext_str: str) -> str:
    """Encrypt a UTF-8 string with AES-256-GCM and a fresh 12-byte random nonce."""
    nonce = os.urandom(12)
    ct_and_tag = AESGCM(key).encrypt(nonce, plaintext_str.encode("utf-8"), None)
    return base64.b64encode(nonce + ct_and_tag).decode("ascii")


def aes_decrypt(key: bytes, token_b64: str) -> str:
    """Decrypt a base64(nonce + ciphertext + tag) token using AES-256-GCM."""
    raw = base64.b64decode(token_b64, validate=True)
    if len(raw) < 28:
        raise ValueError("Encrypted payload too short")
    nonce, ct_and_tag = raw[:12], raw[12:]
    plaintext_bytes = AESGCM(key).decrypt(nonce, ct_and_tag, None)
    return plaintext_bytes.decode("utf-8")

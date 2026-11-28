"""End-to-end encryption helpers derived from the shared room code."""

from __future__ import annotations

import base64
import hashlib
import json
import os
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_PBKDF2_SALT = b"duocine-salt-v1"
_PBKDF2_ITERATIONS = 100_000


def normalize_room_code(room_code: str) -> str:
    """Normalize a room code so minor casing/whitespace differences still match."""
    return room_code.strip().lower()


def derive_room_secrets(room_code: str) -> tuple[str, bytes]:
    """Derive a public topic ID and a 256-bit AES-GCM key from the room code."""
    normalized = normalize_room_code(room_code)
    if not normalized:
        raise ValueError("Room code cannot be empty.")

    enc_key = hashlib.pbkdf2_hmac(
        "sha256",
        normalized.encode("utf-8"),
        _PBKDF2_SALT,
        _PBKDF2_ITERATIONS,
        dklen=32,
    )
    topic_id = hashlib.sha256(
        f"duocine-topic-v1:{normalized}".encode("utf-8")
    ).hexdigest()[:32]
    return topic_id, enc_key


def encrypt_payload(enc_key: bytes, data: dict[str, Any]) -> bytes:
    """Serialize a dict to JSON and encrypt it with AES-256-GCM."""
    plaintext = json.dumps(
        data, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    nonce = os.urandom(12)
    ciphertext = AESGCM(enc_key).encrypt(nonce, plaintext, None)
    return base64.b64encode(nonce + ciphertext)


def decrypt_payload(enc_key: bytes, blob: bytes | str) -> dict[str, Any] | None:
    """Decrypt and parse an AES-256-GCM payload; return None if invalid or tampered."""
    try:
        raw_input = blob.encode("ascii") if isinstance(blob, str) else blob
        raw = base64.b64decode(raw_input, validate=True)
        if len(raw) <= 12:
            return None
        nonce = raw[:12]
        ciphertext = raw[12:]
        plaintext = AESGCM(enc_key).decrypt(nonce, ciphertext, None)
        parsed = json.loads(plaintext.decode("utf-8"))
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None

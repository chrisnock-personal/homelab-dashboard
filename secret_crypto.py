"""Encryption at rest for secrets.db: AES-256-GCM with a key kept in its own file, outside the app folder.

The key file is named by SECRETS_KEY_FILE, or is secrets.key in systemd's $CREDENTIALS_DIRECTORY
(LoadCredential=). It is created by tools/make_secrets_key.py, never by the app.
"""
from __future__ import annotations

import base64
import binascii
import os
from pathlib import Path
from typing import Mapping, Optional

CREDENTIAL_NAME = "secrets.key"


class KeyFileError(Exception):
    """A key is configured but cannot be used. The message is safe to show."""


def _aesgcm():
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError as exc:
        raise KeyFileError("A secrets key is set but the cryptography package is not installed.") from exc
    return AESGCM


def load_key(env: Mapping[str, str]) -> Optional[bytes]:
    """The key, or None when no key is configured (values are then stored unencrypted)."""
    named = (env.get("SECRETS_KEY_FILE") or "").strip()
    if not named:
        folder = (env.get("CREDENTIALS_DIRECTORY") or "").strip()
        if not folder or not (Path(folder) / CREDENTIAL_NAME).exists():
            return None
        named = str(Path(folder) / CREDENTIAL_NAME)
    try:
        key = base64.b64decode(Path(named).read_bytes().strip(), validate=True)
    except (OSError, binascii.Error) as exc:
        raise KeyFileError("The secrets key file could not be read.") from exc
    if len(key) != 32:
        raise KeyFileError("The secrets key file does not hold a 32 byte key.")
    _aesgcm()
    return key


def encrypt(key: bytes, name: str, value: str) -> str:
    """base64(nonce + ciphertext). The secret's name is authenticated, so rows cannot be swapped."""
    nonce = os.urandom(12)
    return base64.b64encode(nonce + _aesgcm()(key).encrypt(nonce, value.encode(), name.encode())).decode()


def decrypt(key: bytes, name: str, stored: str) -> str:
    try:
        raw = base64.b64decode(stored, validate=True)
        return _aesgcm()(key).decrypt(raw[:12], raw[12:], name.encode()).decode()
    except KeyFileError:
        raise
    except Exception as exc:  # InvalidTag, bad base64: the same answer either way
        raise KeyFileError("The secrets key does not match the saved tokens.") from exc

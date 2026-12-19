"""Authenticated request encryption with externally supplied versioned keys."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import SecretStr


class AESRequestProtector:
    def __init__(self, keys: Mapping[str, bytes], active: str) -> None:
        if active not in keys:
            raise ValueError("Active encryption key unavailable")
        for name, key in keys.items():
            if not name.isascii() or not name.isalnum() or len(name) > 64 or len(key) != 32:
                raise ValueError("Invalid encryption key configuration")
        self._keys = dict(keys)
        self._active = active

    def seal(self, payload: bytes, *, context: bytes) -> bytes:
        key_id = self._active.encode("ascii")
        header = b"\x01" + bytes([len(key_id)]) + key_id
        nonce = os.urandom(12)
        cipher = AESGCM(self._keys[self._active])
        return header + nonce + cipher.encrypt(nonce, payload, header + context)

    def open(self, sealed: bytes, *, context: bytes) -> bytes:
        if len(sealed) < 31 or sealed[0] != 1:
            raise ValueError("Invalid protected request envelope")
        size = sealed[1]
        if not 1 <= size <= 64 or len(sealed) < 30 + size:
            raise ValueError("Invalid protected request envelope")
        end = 2 + size
        key_id = sealed[2:end].decode("ascii")
        if key_id not in self._keys:
            raise ValueError("Encryption key unavailable")
        cipher = AESGCM(self._keys[key_id])
        return cipher.decrypt(sealed[end : end + 12], sealed[end + 12 :], sealed[:end] + context)


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("Duplicate encryption key ID")
        result[name] = value
    return result


def configured_protector(keys: SecretStr, active: SecretStr) -> AESRequestProtector:
    """Fail closed when external key configuration is missing or malformed.

    Errors contain neither the raw configuration nor key material.
    """
    try:
        raw = json.loads(keys.get_secret_value(), object_pairs_hook=_unique_keys)
        if not isinstance(raw, dict) or not raw:
            raise ValueError
        decoded: dict[str, bytes] = {}
        for name, value in raw.items():
            if not isinstance(value, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", value):
                raise ValueError
            decoded[name] = bytes.fromhex(value)
        return AESRequestProtector(decoded, active.get_secret_value())
    except (TypeError, ValueError):
        raise ValueError("Invalid or missing operation encryption configuration") from None

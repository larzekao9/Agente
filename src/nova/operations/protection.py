"""Authenticated request encryption with externally supplied versioned keys."""

from __future__ import annotations

import importlib
import os
from collections.abc import Mapping
from typing import Protocol, cast


class _Cipher(Protocol):
    def encrypt(self, nonce: bytes, data: bytes, associated_data: bytes) -> bytes: ...

    def decrypt(self, nonce: bytes, data: bytes, associated_data: bytes) -> bytes: ...


class _CipherFactory(Protocol):
    def __call__(self, key: bytes) -> _Cipher: ...


class AESRequestProtector:
    def __init__(self, keys: Mapping[str, bytes], active: str) -> None:
        if active not in keys:
            raise ValueError("Active encryption key unavailable")
        for name, key in keys.items():
            if not name.isascii() or not name.isalnum() or len(name) > 64 or len(key) != 32:
                raise ValueError("Invalid encryption key configuration")
        module = importlib.import_module("cryptography.hazmat.primitives.ciphers.aead")
        self._factory = cast(_CipherFactory, module.AESGCM)
        self._keys = dict(keys)
        self._active = active

    def seal(self, payload: bytes, *, context: bytes) -> bytes:
        key_id = self._active.encode("ascii")
        header = b"\x01" + bytes([len(key_id)]) + key_id
        nonce = os.urandom(12)
        cipher = self._factory(self._keys[self._active])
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
        cipher = self._factory(self._keys[key_id])
        return cipher.decrypt(sealed[end : end + 12], sealed[end + 12 :], sealed[:end] + context)

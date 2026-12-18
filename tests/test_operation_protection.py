"""Exercise the real optional cryptographic provider."""

import pytest

from nova.operations.protection import AESRequestProtector

pytest.importorskip("cryptography")
from cryptography.exceptions import InvalidTag  # noqa: E402


def test_rotation_and_context_binding() -> None:
    old = AESRequestProtector({"v1": b"a" * 32}, "v1")
    sealed = old.seal(b"original", context=b"tenant-a")
    rotated = AESRequestProtector({"v1": b"a" * 32, "v2": b"b" * 32}, "v2")
    assert rotated.open(sealed, context=b"tenant-a") == b"original"
    with pytest.raises(InvalidTag):
        rotated.open(sealed, context=b"tenant-b")
    with pytest.raises(InvalidTag):
        rotated.open(sealed[:-1] + bytes([sealed[-1] ^ 1]), context=b"tenant-a")
    with pytest.raises(ValueError, match="key unavailable"):
        AESRequestProtector({"v2": b"b" * 32}, "v2").open(sealed, context=b"tenant-a")


def test_random_nonce_and_invalid_configuration() -> None:
    protector = AESRequestProtector({"v1": b"a" * 32}, "v1")
    assert protector.seal(b"x", context=b"a") != protector.seal(b"x", context=b"a")
    with pytest.raises(ValueError):
        AESRequestProtector({"v1": b"short"}, "v1")

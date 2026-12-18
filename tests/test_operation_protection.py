"""Exercise the mandatory cryptographic provider and external configuration."""

import pytest
from cryptography.exceptions import InvalidTag
from pydantic import SecretStr

from nova.operations.protection import AESRequestProtector, configured_protector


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


@pytest.mark.parametrize(
    "raw,active",
    [
        ("", ""),
        ("{}", "v1"),
        ("[]", "v1"),
        ('{"v1": "short-secret"}', "v1"),
        ('{"v1": "' + "ff" * 32 + '"}', "missing"),
        ('{"v1": "' + "ff" * 32 + '", "v1": "' + "aa" * 32 + '"}', "v1"),
    ],
)
def test_external_configuration_rejected_without_key_material(raw: str, active: str) -> None:
    with pytest.raises(ValueError, match="Invalid or missing operation encryption configuration"):
        configured_protector(SecretStr(raw), SecretStr(active))


def test_external_configuration_rotation() -> None:
    old = configured_protector(SecretStr('{"v1": "' + "aa" * 32 + '"}'), SecretStr("v1"))
    original = old.seal(b"data", context=b"operation")
    new = configured_protector(
        SecretStr('{"v1": "' + "aa" * 32 + '", "v2": "' + "bb" * 32 + '"}'),
        SecretStr("v2"),
    )
    assert new.open(original, context=b"operation") == b"data"
    assert new.seal(b"data", context=b"operation")[2:4] == b"v2"

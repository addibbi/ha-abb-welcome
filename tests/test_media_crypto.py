"""Fail-closed tests for session-negotiated ABB media crypto."""

from __future__ import annotations

import base64

import pytest
from conftest import load_modules

crypto = load_modules("media_crypto")["media_crypto"]

_KEY = b"0123456789ABCDEF"
_ENCODED_KEY = base64.b64encode(_KEY).decode("ascii")
_VALID = f"1 {crypto.ABB_AES_SUITE} inline:{_ENCODED_KEY}"


def test_parse_session_crypto_absence_means_plaintext() -> None:
    assert crypto.parse_session_crypto([]) is None
    assert crypto.parse_session_crypto(()) is None


def test_parse_session_crypto_accepts_exact_contract() -> None:
    parsed = crypto.parse_session_crypto([_VALID])

    assert parsed == crypto.SessionCrypto(
        tag=1,
        suite=crypto.ABB_AES_SUITE,
        key=_KEY,
    )
    assert parsed.as_sdp_attribute() == _VALID


@pytest.mark.parametrize(
    "tag",
    ["", "0", "01", "-1", "+1", "1.0", "tag", "1234567890"],
)
def test_parse_session_crypto_rejects_invalid_tag(tag: str) -> None:
    with pytest.raises(crypto.MediaCryptoError):
        crypto.parse_session_crypto(
            [f"{tag} {crypto.ABB_AES_SUITE} inline:{_ENCODED_KEY}"]
        )


@pytest.mark.parametrize(
    "suite",
    [
        "aes_cm_128_hmac_sha1_32",
        "AES_CM_128_HMAC_SHA1_80",
        "AES_128_CM_HMAC_SHA1_32",
        "OTHER",
    ],
)
def test_parse_session_crypto_rejects_unsupported_suite(suite: str) -> None:
    with pytest.raises(crypto.MediaCryptoError):
        crypto.parse_session_crypto([f"1 {suite} inline:{_ENCODED_KEY}"])


@pytest.mark.parametrize(
    "encoded",
    [
        "not-base64!",
        _ENCODED_KEY.rstrip("="),
        f"{_ENCODED_KEY[:4]} {_ENCODED_KEY[4:]}",
        f"{_ENCODED_KEY[:4]}\n{_ENCODED_KEY[4:]}",
    ],
)
def test_parse_session_crypto_rejects_invalid_base64(encoded: str) -> None:
    with pytest.raises(crypto.MediaCryptoError):
        crypto.parse_session_crypto(
            [f"1 {crypto.ABB_AES_SUITE} inline:{encoded}"]
        )


@pytest.mark.parametrize("key_length", [0, 1, 15, 17, 30, 32])
def test_parse_session_crypto_requires_exactly_16_key_bytes(key_length: int) -> None:
    encoded = base64.b64encode(b"k" * key_length).decode("ascii")
    with pytest.raises(crypto.MediaCryptoError):
        crypto.parse_session_crypto(
            [f"1 {crypto.ABB_AES_SUITE} inline:{encoded}"]
        )


@pytest.mark.parametrize(
    "key_params",
    [
        f"inline:{_ENCODED_KEY}|2^20",
        f"inline:{_ENCODED_KEY}|2^20|1:4",
        f"inline:{_ENCODED_KEY}|1:4",
        f"INLINE:{_ENCODED_KEY}",
        _ENCODED_KEY,
    ],
)
def test_parse_session_crypto_rejects_lifetime_mki_and_non_inline_keys(
    key_params: str,
) -> None:
    with pytest.raises(crypto.MediaCryptoError):
        crypto.parse_session_crypto(
            [f"1 {crypto.ABB_AES_SUITE} {key_params}"]
        )


@pytest.mark.parametrize(
    "attributes",
    [
        [_VALID, _VALID],
        [_VALID, f"2 {crypto.ABB_AES_SUITE} inline:{_ENCODED_KEY}"],
        [_VALID, "2 OTHER inline:not-base64!"],
    ],
)
def test_parse_session_crypto_rejects_duplicate_or_ambiguous_attributes(
    attributes: list[str],
) -> None:
    with pytest.raises(crypto.MediaCryptoError):
        crypto.parse_session_crypto(attributes)

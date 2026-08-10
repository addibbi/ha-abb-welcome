"""Strict session-negotiated media crypto for ABB RTP payload envelopes."""

from __future__ import annotations

import base64
import binascii
import re
from collections.abc import Iterable
from dataclasses import dataclass

ABB_AES_SUITE = "AES_CM_128_HMAC_SHA1_32"
_CRYPTO_TAG_RE = re.compile(r"^[1-9][0-9]{0,8}$")


class MediaCryptoError(ValueError):
    """Raised when SDP advertises crypto that cannot be used safely."""


@dataclass(frozen=True, slots=True)
class SessionCrypto:
    """One unambiguous crypto attribute negotiated for a media leg."""

    tag: int
    suite: str
    key: bytes

    def as_sdp_attribute(self) -> str:
        """Return the crypto attribute for a matching SDP answer."""
        encoded = base64.b64encode(self.key).decode("ascii")
        return f"{self.tag} {self.suite} inline:{encoded}"


def parse_session_crypto(attributes: Iterable[str]) -> SessionCrypto | None:
    """Parse ABB's negotiated AES envelope key or fail closed.

    No crypto attribute means a plaintext media leg. Once an attribute is
    present, every part must match the single observed ABB contract: one
    numeric tag, the supported suite and exactly one 16-byte inline key.
    Lifetimes, MKIs, multiple attributes and unsupported suites are rejected
    instead of silently falling back to plaintext.
    """
    values = [str(value or "").strip() for value in attributes]
    if not values:
        return None
    if len(values) != 1:
        raise MediaCryptoError("media leg must advertise exactly one crypto attribute")

    parts = values[0].split()
    if len(parts) != 3:
        raise MediaCryptoError("crypto attribute has an unsupported shape")
    tag_text, suite, key_params = parts
    if not _CRYPTO_TAG_RE.fullmatch(tag_text):
        raise MediaCryptoError("crypto attribute has an invalid tag")
    if suite != ABB_AES_SUITE:
        raise MediaCryptoError("crypto attribute uses an unsupported suite")
    if not key_params.startswith("inline:") or "|" in key_params:
        raise MediaCryptoError("crypto attribute uses unsupported key parameters")

    encoded = key_params.removeprefix("inline:")
    try:
        key = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as err:
        raise MediaCryptoError("crypto attribute contains invalid base64") from err
    if len(key) != 16:
        raise MediaCryptoError("crypto attribute must contain a 16-byte key")
    return SessionCrypto(tag=int(tag_text), suite=suite, key=key)

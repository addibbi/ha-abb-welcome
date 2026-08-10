"""Security boundary for SIP frames exposed on the Home Assistant event bus."""

from __future__ import annotations

import json

from conftest import load_modules

LISTENER = load_modules("sip_listener")["sip_listener"]


def test_sip_frame_summary_redacts_sdes_and_digest_credentials() -> None:
    key = "MDEyMzQ1Njc4OWFiY2RlZg=="
    proxy_authorization = (
        'Digest username="user-a", realm="domain-a", nonce="nonce-a", '
        'uri="sip:door@panel", response="proxy-response-secret"'
    )
    authorization = (
        'Digest username="user-a", realm="domain-a", nonce="nonce-b", '
        'uri="sip:door@panel", response="origin-response-secret"'
    )
    body = (
        f"v=0\r\na=crypto:1 AES_CM_128_HMAC_SHA1_32 "
        f"inline:{key}|2^20|1:4\r\n"
    ).encode()
    raw = (
        "INVITE sip:user-a@host SIP/2.0\r\n"
        f"Proxy-Authorization: {proxy_authorization}\r\n"
        f"Authorization: {authorization}\r\n"
        f"X-Diagnostic: inline:{key}\r\n"
        f"Content-Length: {len(body)}\r\n\r\n"
    ).encode() + body
    frame = LISTENER._SipFrame(
        start_line="INVITE sip:user-a@host SIP/2.0",
        headers=[
            ("Call-ID", "redaction-test"),
            ("CSeq", "1 INVITE"),
            ("Proxy-Authorization", proxy_authorization),
            ("Authorization", authorization),
            ("X-Diagnostic", f"inline:{key}"),
        ],
        body=body,
        raw=raw,
    )

    summary = LISTENER._summarise_frame(frame)
    serialized = json.dumps(summary)

    assert key not in serialized
    assert "proxy-response-secret" not in serialized
    assert "origin-response-secret" not in serialized
    assert summary["headers"]["Proxy-Authorization"] == "<redacted>"
    assert summary["headers"]["Authorization"] == "<redacted>"
    assert summary["headers"]["X-Diagnostic"] == "inline:<redacted>"
    assert "inline:<redacted>|2^20|1:4" in summary["body"]
    assert "Proxy-Authorization: <redacted>" in summary["raw"]
    assert "Authorization: <redacted>" in summary["raw"]
    assert summary["body_bytes"] == len(body)
    assert summary["raw_bytes"] == len(raw)

"""REGISTER auth tests for all three SIP stacks.

The M22401-W's Flexisip challenges REGISTER with ``407 Proxy Authentication
Required`` / ``Proxy-Authenticate``; the mrange gateway uses ``401`` /
``WWW-Authenticate``.  Every stack must answer both (the 401 tests are the
mrange regression fence), and the digest must be computed from each
challenge's realm — Flexisip generates the realm per client, so nothing may
be cached.
"""

from __future__ import annotations

import asyncio
import hashlib
import re

from conftest import load_modules

MODULES = load_modules("sip_listener", "intercom_dialer", "sip_client")
LISTENER = MODULES["sip_listener"]
DIALER = MODULES["intercom_dialer"]
CLIENT = MODULES["sip_client"]


def _listener_frame(text: str):
    raw = text.encode()
    start_line, headers = LISTENER._parse_headers(raw)
    return LISTENER._SipFrame(
        start_line=start_line, headers=headers, body=b"", raw=raw
    )


def _dialer_frame(start_line: str, headers: list[tuple[str, str]]):
    return DIALER.SipFrame(
        start_line=start_line, headers=headers, body=b"", raw=b""
    )


def _client_frame(start_line: str, headers: list[tuple[str, str]]):
    return CLIENT.SipFrame(start_line=start_line, headers=headers, body=b"")


CHALLENGE_407 = 'Digest realm="10.0.0.99", nonce="n407", qop="auth"'
CHALLENGE_401 = 'Digest realm="ipgw", nonce="n401", qop="auth"'


# --------------------------------------------------------------------------
# sip_listener
# --------------------------------------------------------------------------


def _run_listener_register(challenge_status: str, challenge_header: str,
                           ok_headers: str = "Expires: 600\r\n"):
    listener = LISTENER.SipListener(
        "192.0.2.99", "user-a", "pass-a", "domain-a"
    )
    sent: list[list[str]] = []

    async def fake_send(_writer, method, _uri, headers, _body):
        assert method == "REGISTER"
        sent.append(list(headers))

    responses = [
        _listener_frame(
            f"SIP/2.0 {challenge_status}\r\n{challenge_header}\r\n\r\n"
        ),
        _listener_frame(f"SIP/2.0 200 OK\r\n{ok_headers}\r\n"),
    ]

    async def fake_read(*_args, **_kwargs):
        return responses.pop(0)

    listener._send_request = fake_send
    listener._read_transaction_response = fake_read
    cseq, granted = asyncio.run(
        listener._do_register(None, None, "10.0.0.5", 5555, 1, 600)
    )
    return sent, cseq, granted


def test_listener_register_answers_407_with_proxy_authorization() -> None:
    sent, cseq, granted = _run_listener_register(
        "407 Proxy Authentication Required",
        f"Proxy-Authenticate: {CHALLENGE_407}",
    )
    assert len(sent) == 2
    retry = sent[1]
    auth = [h for h in retry if h.startswith("Proxy-Authorization: Digest ")]
    assert len(auth) == 1
    assert 'realm="10.0.0.99"' in auth[0]
    assert not any(h.startswith("Authorization:") for h in retry)
    assert cseq == 2
    assert granted == 600


def test_listener_register_still_answers_401_with_authorization() -> None:
    """mrange regression fence."""
    sent, _cseq, granted = _run_listener_register(
        "401 Unauthorized",
        f"WWW-Authenticate: {CHALLENGE_401}",
        ok_headers=(
            "Contact: <sip:user-a@10.0.0.5:5555;transport=tls>;expires=300\r\n"
        ),
    )
    retry = sent[1]
    auth = [h for h in retry if h.startswith("Authorization: Digest ")]
    assert len(auth) == 1
    assert 'realm="ipgw"' in auth[0]
    assert not any(h.startswith("Proxy-Authorization:") for h in retry)
    # No Expires header in the 200: the Contact expires= param wins.
    assert granted == 300


def test_listener_honors_granted_expires_window() -> None:
    _sent, _cseq, granted = _run_listener_register(
        "407 Proxy Authentication Required",
        f"Proxy-Authenticate: {CHALLENGE_407}",
        ok_headers="Expires: 120\r\n",
    )
    assert granted == 120
    assert LISTENER._refresh_interval(120) == 60.0
    assert LISTENER._refresh_interval(600) == 540.0
    assert LISTENER._refresh_interval(90) == 45.0
    # No grant info at all -> fall back to the requested/default schedule.
    assert LISTENER._refresh_interval(0) == 540.0


def test_dynamic_realm_changes_the_digest() -> None:
    """Two different realms must produce two different digest responses.

    The cnonce is random, so instead of comparing raw headers we recompute
    the expected response from each header's own cnonce — proving the realm
    from the challenge participates in HA1 exactly per RFC 2617.
    """
    for realm in ("realm-one", "realm-two"):
        params = {"realm": realm, "nonce": "shared-nonce", "qop": "auth"}
        header = LISTENER._digest_response(
            "user-a", "pass-a", "REGISTER", "sip:domain-a", params
        )
        cnonce = re.search(r'cnonce="([^"]+)"', header).group(1)
        response = re.search(r'response="([a-f0-9]{32})"', header).group(1)
        ha1 = hashlib.md5(f"user-a:{realm}:pass-a".encode()).hexdigest()
        ha2 = hashlib.md5(b"REGISTER:sip:domain-a").hexdigest()
        expected = hashlib.md5(
            f"{ha1}:shared-nonce:00000001:{cnonce}:auth:{ha2}".encode()
        ).hexdigest()
        assert response == expected


# --------------------------------------------------------------------------
# intercom_dialer
# --------------------------------------------------------------------------


def _run_dialer_register(status_line: str, headers: list[tuple[str, str]]):
    dialer = DIALER.IntercomDialer(
        host="192.0.2.99", username="user-a", password="pass-a",
        domain="domain-a",
    )
    dialer._local_ip = "10.0.0.5"
    dialer._local_port = 5555
    dialer._cseq = 1
    sent: list[list[str]] = []

    async def fake_send(method, _uri, hdrs):
        assert method == "REGISTER"
        sent.append(list(hdrs))

    responses = [
        _dialer_frame(status_line, headers),
        _dialer_frame("SIP/2.0 200 OK", [("CSeq", "2 REGISTER")]),
    ]

    async def fake_await(_predicate, timeout=10.0):
        return responses.pop(0)

    dialer._send_request = fake_send
    dialer._await_response = fake_await
    asyncio.run(dialer._register(600))
    return sent


def test_dialer_register_answers_407_with_proxy_authorization() -> None:
    sent = _run_dialer_register(
        "SIP/2.0 407 Proxy Authentication Required",
        [("CSeq", "1 REGISTER"), ("Proxy-Authenticate", CHALLENGE_407)],
    )
    assert len(sent) == 2
    retry = sent[1]
    assert any(h.startswith("Proxy-Authorization: Digest ") for h in retry)
    assert not any(h.startswith("Authorization:") for h in retry)


def test_dialer_register_still_answers_401_with_authorization() -> None:
    sent = _run_dialer_register(
        "SIP/2.0 401 Unauthorized",
        [("CSeq", "1 REGISTER"), ("WWW-Authenticate", CHALLENGE_401)],
    )
    retry = sent[1]
    assert any(h.startswith("Authorization: Digest ") for h in retry)
    assert not any(h.startswith("Proxy-Authorization:") for h in retry)


# --------------------------------------------------------------------------
# sip_client
# --------------------------------------------------------------------------


class _FakeSock:
    def __init__(self) -> None:
        self.sent: list[bytes] = []

    def sendall(self, data: bytes) -> None:
        self.sent.append(data)


class _FakeStream:
    def __init__(self, responses) -> None:
        self.sock = _FakeSock()
        self._responses = list(responses)

    def recv_final_response(self):
        return self._responses.pop(0)


def _run_client_register(challenge_frame):
    stream = _FakeStream(
        [challenge_frame, _client_frame("SIP/2.0 200 OK", [])]
    )
    gw = CLIENT.GatewayConfig(
        sip_domain="domain-a", gw_host="192.0.2.99", gw_port=5061,
        transport="tls",
    )
    CLIENT._register_client(stream, "10.0.0.5", 5555, gw, "user-a", "pass-a")
    return stream.sock.sent


def test_client_register_answers_407_with_proxy_authorization() -> None:
    sent = _run_client_register(
        _client_frame(
            "SIP/2.0 407 Proxy Authentication Required",
            [("Proxy-Authenticate", CHALLENGE_407)],
        )
    )
    assert len(sent) == 2
    assert b"Proxy-Authorization: Digest " in sent[1]
    assert b"\r\nAuthorization:" not in sent[1]


def test_client_register_still_answers_401_with_authorization() -> None:
    sent = _run_client_register(
        _client_frame(
            "SIP/2.0 401 Unauthorized",
            [("WWW-Authenticate", CHALLENGE_401)],
        )
    )
    assert len(sent) == 2
    assert b"\r\nAuthorization: Digest " in sent[1]
    assert b"Proxy-Authorization:" not in sent[1]

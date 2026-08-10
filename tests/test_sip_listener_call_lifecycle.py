"""Offline lifecycle contract for realtime SIP ring observation."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

from conftest import load_modules

LISTENER = load_modules("sip_listener")["sip_listener"]


class _Writer:
    def __init__(self) -> None:
        self.data = bytearray()

    def write(self, data: bytes) -> None:
        self.data.extend(data)

    async def drain(self) -> None:
        return None


def _invite(call_id: str = "ring-1") -> object:
    raw = (
        "INVITE sip:ha@example.invalid SIP/2.0\r\n"
        "Via: SIP/2.0/TLS panel.invalid;branch=z9hG4bK-ring\r\n"
        "From: <sip:100000001@example.invalid>;tag=remote\r\n"
        "To: <sip:ha@example.invalid>\r\n"
        f"Call-ID: {call_id}\r\n"
        "CSeq: 1 INVITE\r\n"
        "Content-Length: 0\r\n\r\n"
    ).encode()
    frame = LISTENER._SipFrame(
        start_line="INVITE sip:ha@example.invalid SIP/2.0",
        headers=[
            ("Via", "SIP/2.0/TLS panel.invalid;branch=z9hG4bK-ring"),
            ("From", "<sip:100000001@example.invalid>;tag=remote"),
            ("To", "<sip:ha@example.invalid>"),
            ("Call-ID", call_id),
            ("CSeq", "1 INVITE"),
            ("Content-Length", "0"),
        ],
        body=b"",
        raw=raw,
    )
    frame._received_at = time.time()
    return frame


def _listener(*, on_ring=None, on_call_ended=None):
    return LISTENER.SipListener(
        host="192.0.2.10",
        username="ha",
        password="secret",
        domain="example.invalid",
        on_ring=on_ring,
        on_call_ended=on_call_ended,
    )


def test_incoming_invite_emits_ring_and_is_finished_after_disconnect() -> None:
    rings: list[object] = []
    ended: list[tuple[str, str]] = []
    listener = _listener(
        on_ring=rings.append,
        on_call_ended=lambda call_id, reason: ended.append((call_id, reason)),
    )
    writer = _Writer()

    asyncio.run(
        listener._handle_invite(
            _invite(), writer, "192.0.2.20", 5061
        )
    )

    assert len(rings) == 1
    assert rings[0].caller_user == "100000001"
    assert rings[0].call_id == "ring-1"
    assert b"SIP/2.0 100 Trying" in writer.data
    assert listener.pending_call_for_station("100000001")

    listener._finish_open_invites("listener_disconnected")
    listener._finish_open_invites("listener_disconnected")

    assert ended == [("ring-1", "listener_disconnected")]


def test_expired_pending_invite_notifies_once() -> None:
    ended: list[tuple[str, str]] = []
    listener = _listener(
        on_call_ended=lambda call_id, reason: ended.append((call_id, reason))
    )
    frame = _invite("expired-1")
    frame._received_at = time.time() - 46
    listener._open_invites["expired-1"] = frame

    assert not listener.pending_call_for_station("100000001")
    assert not listener.pending_call_for_station("100000001")

    assert ended == [("expired-1", "invite_expired")]


def test_accepted_dialog_end_notifies_only_when_dialog_was_open() -> None:
    ended: list[tuple[str, str]] = []
    listener = _listener(
        on_call_ended=lambda call_id, reason: ended.append((call_id, reason))
    )
    listener._accepted_dialogs["accepted-1"] = LISTENER._AcceptedDialog(
        call=SimpleNamespace()
    )

    listener._finish_accepted_dialog("accepted-1", "remote_bye")
    listener._finish_accepted_dialog("accepted-1", "remote_bye")

    assert ended == [("accepted-1", "remote_bye")]

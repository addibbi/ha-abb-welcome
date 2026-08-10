"""Outbound M22401 unlock dialog and response-correlation contracts."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from conftest import load_modules

DIALER = load_modules("intercom_dialer")["intercom_dialer"]


class _FakeDatagramSocket:
    def __init__(self, port: int) -> None:
        self.port = port
        self.closed = False

    def bind(self, _address: tuple[str, int]) -> None:
        return None

    def getsockname(self) -> tuple[str, int]:
        return ("127.0.0.1", self.port)

    def close(self) -> None:
        self.closed = True


class _FakeWriter:
    def __init__(self) -> None:
        self.sent: list[bytes] = []
        self.closing = False

    def write(self, data: bytes) -> None:
        self.sent.append(data)

    async def drain(self) -> None:
        return None

    def is_closing(self) -> bool:
        return self.closing


def _dialer() -> object:
    dialer = DIALER.IntercomDialer(
        host="192.0.2.99",
        username="user-a",
        password="pass-a",
        domain="sip.example.invalid",
    )
    dialer._media_ip = "127.0.0.1"
    return dialer


def _door() -> object:
    return DIALER.Door(
        name="Front door",
        address="sip:100000001@sip.example.invalid",
        station_id="100000001",
    )


def _response(status: str, call_id: str, cseq: int) -> object:
    return DIALER.SipFrame(
        start_line=f"SIP/2.0 {status}",
        headers=[("Call-ID", call_id), ("CSeq", f"{cseq} MESSAGE")],
        body=b"",
        raw=b"",
    )


def test_outbound_unlock_is_exactly_invite_message_bye() -> None:
    async def exercise() -> None:
        dialer = _dialer()
        call = SimpleNamespace(call_id="outbound-call")
        events: list[str] = []
        sockets = [_FakeDatagramSocket(4000), _FakeDatagramSocket(4002)]
        dialer.ensure_connected = AsyncMock(
            side_effect=lambda: events.append("connect")
        )
        dialer._dial_serialized = AsyncMock(
            side_effect=lambda *_args, **_kwargs: (
                events.append("invite"),
                call,
            )[1]
        )
        dialer._send_active_message_serialized = AsyncMock(
            side_effect=lambda *_args, **_kwargs: (
                events.append("message"),
                _response("200 OK", call.call_id, 1),
            )[1]
        )
        dialer._hangup_serialized = AsyncMock(
            side_effect=lambda **_kwargs: events.append("bye")
        )

        with patch.object(DIALER.socket, "socket", side_effect=sockets):
            result = await dialer.unlock_door(_door(), "1")

        assert result is True
        assert events == ["connect", "invite", "message", "bye"]
        assert dialer._dial_serialized.await_count == 1
        dialer._dial_serialized.assert_awaited_once_with(
            _door(),
            audio_port=4000,
            video_port=4002,
            retry_on_connection_loss=False,
        )
        dialer._send_active_message_serialized.assert_awaited_once_with(
            "1", timeout=5.0, call_id="outbound-call"
        )
        dialer._hangup_serialized.assert_awaited_once_with(
            call_id="outbound-call"
        )
        assert all(sock.closed for sock in sockets)

    asyncio.run(exercise())


def test_outbound_message_timeout_is_uncertain_no_retry_and_still_bye() -> None:
    async def exercise() -> None:
        dialer = _dialer()
        call = SimpleNamespace(call_id="outbound-call")
        sockets = [_FakeDatagramSocket(4000), _FakeDatagramSocket(4002)]
        dialer.ensure_connected = AsyncMock()
        dialer._dial_serialized = AsyncMock(return_value=call)
        dialer._send_active_message_serialized = AsyncMock(return_value=None)
        dialer._hangup_serialized = AsyncMock()

        with patch.object(DIALER.socket, "socket", side_effect=sockets):
            result = await dialer.unlock_door(_door(), "1", timeout=0.01)

        assert result is False
        assert dialer._dial_serialized.await_count == 1
        assert dialer._send_active_message_serialized.await_count == 1
        dialer._hangup_serialized.assert_awaited_once_with(
            call_id="outbound-call"
        )
        assert all(sock.closed for sock in sockets)

    asyncio.run(exercise())


def test_cancellation_after_invite_cleans_dialog_and_sockets_without_retry() -> None:
    async def exercise() -> None:
        dialer = _dialer()
        call = SimpleNamespace(call_id="outbound-call")
        sockets = [_FakeDatagramSocket(4000), _FakeDatagramSocket(4002)]
        dialer.ensure_connected = AsyncMock()
        dialer._dial_serialized = AsyncMock(return_value=call)
        dialer._send_active_message_serialized = AsyncMock(
            side_effect=asyncio.CancelledError
        )
        dialer._hangup_serialized = AsyncMock()

        with (
            patch.object(DIALER.socket, "socket", side_effect=sockets),
            pytest.raises(asyncio.CancelledError),
        ):
            await dialer.unlock_door(_door(), "1")

        assert dialer._dial_serialized.await_count == 1
        assert dialer._send_active_message_serialized.await_count == 1
        dialer._hangup_serialized.assert_awaited_once_with(
            call_id="outbound-call"
        )
        assert all(sock.closed for sock in sockets)

    asyncio.run(exercise())


def test_message_response_requires_matching_call_id_cseq_and_method() -> None:
    async def exercise() -> None:
        dialer = _dialer()
        writer = _FakeWriter()
        dialer._writer = writer
        dialer._local_ip = "10.0.0.5"
        dialer._local_port = 5555
        dialer._cseq = 9
        dialer._call = DIALER.CallState(
            door=_door(),
            call_id="active-call",
            local_tag="local",
            remote_tag="remote",
            invite_cseq=8,
            request_uri="sip:100000001@sip.example.invalid",
            remote_contact="sip:100000001@192.0.2.99:5061;transport=tls",
            audio_local_port=4000,
            video_local_port=4002,
            answer=DIALER.ParsedSdp(),
        )

        action = asyncio.create_task(
            dialer.send_active_message(
                "1", timeout=0.2, call_id="active-call"
            )
        )
        while not writer.sent:
            await asyncio.sleep(0)

        await dialer._inbound_queue.put(_response("200 OK", "other-call", 9))
        await dialer._inbound_queue.put(_response("200 OK", "active-call", 10))
        await dialer._inbound_queue.put(_response("100 Trying", "active-call", 9))
        assert action.done() is False
        await dialer._inbound_queue.put(_response("200 OK", "active-call", 9))

        response = await action
        assert response is not None
        assert response.status_code == 200
        assert len(writer.sent) == 1
        assert b"Call-ID: active-call" in writer.sent[0]
        assert b"CSeq: 9 MESSAGE" in writer.sent[0]

    asyncio.run(exercise())


def test_replaced_call_id_is_rejected_before_message_write() -> None:
    async def exercise() -> None:
        dialer = _dialer()
        writer = _FakeWriter()
        dialer._writer = writer
        dialer._call = SimpleNamespace(call_id="new-call")

        with pytest.raises(RuntimeError, match="active SIP call changed"):
            await dialer.send_active_message("1", call_id="old-call")
        assert writer.sent == []

    asyncio.run(exercise())

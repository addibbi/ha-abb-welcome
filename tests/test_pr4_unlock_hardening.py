"""Adversarial offline contracts for fail-closed M22401 unlock handling."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from conftest import load_modules

MODULES = load_modules(
    "gateway_profile",
    "gateway_runtime",
    "intercom_dialer",
    "sip_listener",
)
PROFILE = MODULES["gateway_profile"]
RUNTIME = MODULES["gateway_runtime"]
DIALER = MODULES["intercom_dialer"]
LISTENER = MODULES["sip_listener"]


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

    def close(self) -> None:
        self.closing = True

    async def wait_closed(self) -> None:
        return None


class _AckBlockingWriter(_FakeWriter):
    def __init__(self) -> None:
        super().__init__()
        self.ack_drain_entered = asyncio.Event()
        self._release_ack = asyncio.Event()

    async def drain(self) -> None:
        if self.sent[-1].startswith(b"ACK "):
            self.ack_drain_entered.set()
            await self._release_ack.wait()


class _NeverDrainWriter(_FakeWriter):
    async def drain(self) -> None:
        await asyncio.Event().wait()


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


def _door(
    *,
    station_id: str = "100000001",
    address: str = "sip:100000001@sip.example.invalid",
) -> dict[str, str]:
    return {
        "name": "Front door",
        "station_id": station_id,
        "address": address,
    }


def _door_object(
    *,
    station_id: str = "100000001",
    address: str = "sip:100000001@sip.example.invalid",
) -> Any:
    return DIALER.Door(
        name="Front door",
        station_id=station_id,
        address=address,
    )


def _runtime(*, listener: Any, dialer: Any) -> Any:
    return RUNTIME.GatewayRuntime(
        profile=PROFILE.get_gateway_profile(PROFILE.GATEWAY_KIND_M22401),
        coordinator=object(),
        unlock_adapter=RUNTIME.M22401UnlockAdapter(),
        sip_listener=listener,
        intercom_dialer=dialer,
    )


def _listener_with_dialog(
    *,
    station_id: str = "100000001",
    call_id: str = "accepted-call",
    confirmed: bool = True,
) -> tuple[Any, _FakeWriter, Any]:
    listener = LISTENER.SipListener(
        host="192.0.2.99",
        username="user-a",
        password="pass-a",
        domain="sip.example.invalid",
    )
    writer = _FakeWriter()
    listener._reader = object()
    listener._writer = writer
    listener._local_ip = "10.0.0.5"
    listener._local_port = 5555
    call = LISTENER.AcceptedIncomingCall(
        caller_uri=f"sip:{station_id}@panel",
        caller_user=station_id,
        call_id=call_id,
        local_tag="local",
        remote_tag="remote",
        invite_cseq=20,
        remote_contact=f"sip:{station_id}@192.0.2.99:5061;transport=tls",
        local_contact="<sip:user-a@10.0.0.5:5555;transport=tls>",
        from_header=f"<sip:{station_id}@panel>;tag=remote",
        to_header="<sip:root@sip.example.invalid>;tag=local",
        remote_sdp=LISTENER.ParsedSdp(),
        audio_local_port=4000,
        video_local_port=4002,
        ack_received=confirmed,
    )
    dialog = LISTENER._AcceptedDialog(call=call, ack_received=confirmed)
    if confirmed:
        dialog.ack_event.set()
        dialog.action_ready_event.set()
    listener._accepted_dialogs[call_id] = dialog
    return listener, writer, dialog


def _response(
    status: str,
    call_id: str,
    cseq: int,
    method: str = "MESSAGE",
    *headers: tuple[str, str],
) -> Any:
    return LISTENER._SipFrame(
        start_line=f"SIP/2.0 {status}",
        headers=[("Call-ID", call_id), ("CSeq", f"{cseq} {method}"), *headers],
        body=b"",
        raw=b"",
    )


def _request(
    method: str,
    *,
    call_id: str = "accepted-call",
    cseq: int = 20,
    remote_tag: str = "remote",
    local_tag: str = "local",
) -> Any:
    return LISTENER._SipFrame(
        start_line=f"{method} sip:user-a@sip.example.invalid SIP/2.0",
        headers=[
            ("Via", "SIP/2.0/TLS panel;branch=z9hG4bK-test"),
            ("From", f"<sip:100000001@panel>;tag={remote_tag}"),
            ("To", f"<sip:user-a@sip.example.invalid>;tag={local_tag}"),
            ("Call-ID", call_id),
            ("CSeq", f"{cseq} {method}"),
        ],
        body=b"",
        raw=b"",
    )


def _dialer() -> Any:
    dialer = DIALER.IntercomDialer(
        host="192.0.2.99",
        username="user-a",
        password="pass-a",
        domain="sip.example.invalid",
    )
    dialer._media_ip = "127.0.0.1"
    return dialer


def _active_call(door: Any) -> Any:
    return DIALER.CallState(
        door=door,
        call_id="active-call",
        local_tag="local",
        remote_tag="remote",
        invite_cseq=8,
        request_uri=door.address,
        remote_contact="sip:100000001@192.0.2.99:5061;transport=tls",
        audio_local_port=4000,
        video_local_port=4002,
        answer=DIALER.ParsedSdp(),
    )


def _line_header(headers: list[str], name: str) -> str:
    prefix = f"{name.lower()}:"
    return next(
        line.split(":", 1)[1].strip()
        for line in headers
        if line.lower().startswith(prefix)
    )


def _dialer_response(
    status: str,
    *headers: tuple[str, str],
    body: bytes = b"",
) -> Any:
    return DIALER.SipFrame(
        start_line=f"SIP/2.0 {status}",
        headers=list(headers),
        body=body,
        raw=b"",
    )


def test_adapter_rejects_concurrent_second_press_without_queueing() -> None:
    async def exercise() -> None:
        entered = asyncio.Event()
        release = asyncio.Event()

        async def unlock_incoming(*_args: Any) -> bool:
            entered.set()
            await release.wait()
            return True

        listener = SimpleNamespace(
            unlock_accepted_call=AsyncMock(side_effect=unlock_incoming)
        )
        dialer = SimpleNamespace(unlock_door=AsyncMock(return_value=True))
        runtime = _runtime(listener=listener, dialer=dialer)

        first = asyncio.create_task(runtime.async_unlock(object(), _door()))
        await entered.wait()
        assert await runtime.async_unlock(object(), _door()) is False
        assert listener.unlock_accepted_call.await_count == 1
        release.set()
        assert await first is True
        assert listener.unlock_accepted_call.await_count == 1
        dialer.unlock_door.assert_not_awaited()

    asyncio.run(exercise())


@pytest.mark.parametrize(
    ("station_id", "address"),
    [
        ("100000001", "sip:100000001@sip.example.invalid\r\nMESSAGE sip:x"),
        ("100000001", "sip:999999999@sip.example.invalid"),
    ],
)
def test_adapter_rejects_crlf_and_station_address_mismatch(
    station_id: str,
    address: str,
) -> None:
    listener = SimpleNamespace(unlock_accepted_call=AsyncMock(return_value=True))
    dialer = SimpleNamespace(unlock_door=AsyncMock(return_value=True))
    runtime = _runtime(listener=listener, dialer=dialer)

    assert asyncio.run(
        runtime.async_unlock(
            object(), _door(station_id=station_id, address=address)
        )
    ) is False
    listener.unlock_accepted_call.assert_not_awaited()
    dialer.unlock_door.assert_not_awaited()


def test_listener_rejects_crlf_body_before_sip_transaction() -> None:
    async def exercise() -> None:
        listener, _writer, _dialog = _listener_with_dialog()
        listener._send_transaction = AsyncMock()

        assert await listener.unlock_accepted_call(
            "100000001", "1\r\nMESSAGE sip:x"
        ) is False
        listener._send_transaction.assert_not_awaited()

    asyncio.run(exercise())


def test_listener_refuses_ambiguous_same_station_dialogs() -> None:
    async def exercise() -> None:
        listener, _writer, first = _listener_with_dialog(call_id="call-one")
        second = LISTENER._AcceptedDialog(
            call=LISTENER.AcceptedIncomingCall(
                **{
                    **vars(first.call),
                    "call_id": "call-two",
                }
            ),
            ack_received=True,
        )
        second.action_ready_event.set()
        listener._accepted_dialogs["call-two"] = second
        listener._send_transaction = AsyncMock()

        assert await listener.unlock_accepted_call("100000001", "1") is False
        listener._send_transaction.assert_not_awaited()

    asyncio.run(exercise())


def test_remote_end_while_waiting_for_ack_never_sends_message() -> None:
    async def exercise() -> None:
        listener, _writer, dialog = _listener_with_dialog(confirmed=False)
        listener._send_transaction = AsyncMock()
        action = asyncio.create_task(
            listener.unlock_accepted_call("100000001", "1", timeout=0.01)
        )
        await asyncio.sleep(0)

        listener._finish_accepted_dialog(dialog.call.call_id, "remote_bye")

        assert await action is False
        listener._send_transaction.assert_not_awaited()

    asyncio.run(exercise())


def test_cancelling_transaction_removes_exact_pending_waiter() -> None:
    async def exercise() -> None:
        listener = LISTENER.SipListener(
            "192.0.2.99", "user-a", "pass-a", "sip.example.invalid"
        )
        writer = _FakeWriter()
        reader = object()
        listener._reader = reader
        listener._writer = writer
        transaction = asyncio.create_task(
            listener._send_transaction(
                reader,
                writer,
                "MESSAGE",
                "sip:100000001@panel",
                ["Call-ID: exact-call", "CSeq: 7 MESSAGE"],
                "1",
                5.0,
            )
        )
        while not writer.sent:
            await asyncio.sleep(0)
        assert ("exact-call", 7, "MESSAGE") in listener._pending_transactions

        transaction.cancel()
        with pytest.raises(asyncio.CancelledError):
            await transaction
        assert listener._pending_transactions == {}

    asyncio.run(exercise())


@pytest.mark.parametrize(
    ("status", "challenge_name", "authorization_name"),
    [
        ("401 Unauthorized", "WWW-Authenticate", "Authorization"),
        (
            "407 Proxy Authentication Required",
            "Proxy-Authenticate",
            "Proxy-Authorization",
        ),
    ],
)
def test_digest_challenge_retries_once_with_new_cseq_and_redacts_auth(
    status: str,
    challenge_name: str,
    authorization_name: str,
) -> None:
    async def exercise() -> None:
        listener, _writer, dialog = _listener_with_dialog()
        calls: list[tuple[Any, ...]] = []
        challenge = _response(
            status,
            dialog.call.call_id,
            1,
            "MESSAGE",
            (
                challenge_name,
                'Digest realm="abb", nonce="nonce-a", qop="auth"',
            ),
        )

        async def send_transaction(*args: Any) -> Any:
            calls.append(args)
            return challenge

        listener._send_transaction = send_transaction

        assert await listener.unlock_accepted_call("100000001", "1") is False
        assert len(calls) == 2
        first_headers = calls[0][4]
        second_headers = calls[1][4]
        assert "CSeq: 1 MESSAGE" in first_headers
        assert "CSeq: 2 MESSAGE" in second_headers
        assert not any(
            header.startswith(("Authorization:", "Proxy-Authorization:"))
            for header in first_headers
        )
        auth_line = next(
            header
            for header in second_headers
            if header.startswith(f"{authorization_name}:")
        )
        assert "response=" in auth_line

        frame = LISTENER._SipFrame(
            start_line="MESSAGE sip:door SIP/2.0",
            headers=[
                (authorization_name, auth_line.split(":", 1)[1].strip()),
            ],
            body=b"",
            raw=f"MESSAGE sip:door SIP/2.0\r\n{auth_line}\r\n".encode(),
        )
        summary = LISTENER._summarise_frame(frame)
        assert summary["headers"][authorization_name] == "<redacted>"
        assert "response=" not in summary["raw"]
        assert f"{authorization_name}: <redacted>" in summary["raw"]

    asyncio.run(exercise())


def test_record_route_loose_and_strict_routing_contracts() -> None:
    remote = "sip:100000001@panel.example.invalid"
    loose = (
        "<sip:edge.example.invalid;lr>",
        "<sip:core.example.invalid;lr>",
    )
    assert LISTENER._dialog_target_and_routes(remote, loose) == (
        remote,
        [f"Route: {route}" for route in loose],
    )

    strict = (
        "<sip:strict.example.invalid>",
        "<sip:core.example.invalid;lr>",
    )
    assert LISTENER._dialog_target_and_routes(remote, strict) == (
        "sip:strict.example.invalid",
        [
            "Route: <sip:core.example.invalid;lr>",
            f"Route: <{remote}>",
        ],
    )


def test_mismatched_ack_and_bye_cannot_enable_or_close_dialog() -> None:
    async def exercise() -> None:
        listener, writer, dialog = _listener_with_dialog(confirmed=False)

        await listener._dispatch(
            _request("ACK", cseq=21),
            writer,
            listener._local_ip,
            listener._local_port,
        )
        await listener._dispatch(
            _request("ACK", cseq=20, remote_tag="wrong-remote"),
            writer,
            listener._local_ip,
            listener._local_port,
        )
        assert dialog.ack_received is False
        assert dialog.call.ack_received is False
        assert dialog.ack_event.is_set() is False
        assert dialog.action_ready_event.is_set() is False

        await listener._dispatch(
            _request("BYE", cseq=21, local_tag="wrong-local"),
            writer,
            listener._local_ip,
            listener._local_port,
        )
        assert listener._accepted_dialogs[dialog.call.call_id] is dialog
        assert dialog.ended_event.is_set() is False
        assert any(b"SIP/2.0 481" in packet for packet in writer.sent)

    asyncio.run(exercise())


def test_dialer_reuses_only_active_call_for_same_door() -> None:
    async def exercise() -> None:
        dialer = _dialer()
        door = _door_object()
        dialer._call = _active_call(door)
        dialer._send_active_message_serialized = AsyncMock(
            return_value=DIALER.SipFrame(
                start_line="SIP/2.0 200 OK",
                headers=[],
                body=b"",
                raw=b"",
            )
        )
        dialer.ensure_connected = AsyncMock()

        assert await dialer.unlock_door(door, "1") is True
        dialer._send_active_message_serialized.assert_awaited_once_with(
            "1", timeout=5.0, call_id="active-call"
        )
        dialer.ensure_connected.assert_not_awaited()

        dialer._send_active_message_serialized.reset_mock()
        other = _door_object(
            station_id="200000002",
            address="sip:200000002@sip.example.invalid",
        )
        assert await dialer.unlock_door(other, "1") is False
        dialer._send_active_message_serialized.assert_not_awaited()
        dialer.ensure_connected.assert_not_awaited()

    asyncio.run(exercise())


def test_confirmed_unlock_survives_teardown_failure_and_disables_dial_retry() -> None:
    async def exercise() -> None:
        dialer = _dialer()
        call = SimpleNamespace(call_id="outbound-call")
        sockets = [_FakeDatagramSocket(4000), _FakeDatagramSocket(4002)]
        dialer.ensure_connected = AsyncMock()
        dialer._dial_serialized = AsyncMock(return_value=call)
        dialer._send_active_message_serialized = AsyncMock(
            return_value=DIALER.SipFrame(
                start_line="SIP/2.0 200 OK",
                headers=[],
                body=b"",
                raw=b"",
            )
        )
        dialer._hangup_serialized = AsyncMock(
            side_effect=ConnectionError("BYE connection lost")
        )
        dialer._reset_uncertain_unlock_serialized = AsyncMock()

        with patch.object(DIALER.socket, "socket", side_effect=sockets):
            assert await dialer.unlock_door(_door_object(), "1") is True

        dialer._dial_serialized.assert_awaited_once_with(
            _door_object(),
            audio_port=4000,
            video_port=4002,
            retry_on_connection_loss=False,
        )
        dialer._reset_uncertain_unlock_serialized.assert_awaited_once()
        assert all(sock.closed for sock in sockets)

    asyncio.run(exercise())


def test_cancel_after_invite_200_during_ack_drain_sends_bye_not_message() -> None:
    async def exercise() -> None:
        dialer = _dialer()
        writer = _AckBlockingWriter()
        sockets = [_FakeDatagramSocket(4000), _FakeDatagramSocket(4002)]
        dialer._writer = writer
        dialer._reader = object()
        dialer._local_ip = "10.0.0.5"
        dialer._local_port = 5555
        dialer._cseq = 10
        dialer.ensure_connected = AsyncMock()
        invite_ok = DIALER.SipFrame(
            start_line="SIP/2.0 200 OK",
            headers=[
                ("To", "<sip:100000001@sip.example.invalid>;tag=remote"),
                (
                    "Contact",
                    "<sip:100000001@192.0.2.99:5061;transport=tls>",
                ),
                ("Content-Type", "application/sdp"),
            ],
            body=b"v=0\r\n",
            raw=b"",
        )
        bye_ok = DIALER.SipFrame(
            start_line="SIP/2.0 200 OK",
            headers=[],
            body=b"",
            raw=b"",
        )
        dialer._await_final_response = AsyncMock(
            side_effect=[invite_ok, bye_ok]
        )

        with patch.object(DIALER.socket, "socket", side_effect=sockets):
            action = asyncio.create_task(dialer.unlock_door(_door_object(), "1"))
            await writer.ack_drain_entered.wait()
            action.cancel()
            with pytest.raises(asyncio.CancelledError):
                await action

        methods = [packet.split(b" ", 1)[0] for packet in writer.sent]
        assert methods == [b"INVITE", b"ACK", b"BYE"]
        assert b"MESSAGE" not in methods
        invite_cseq = next(
            int(line.split()[1])
            for line in writer.sent[0].split(b"\r\n")
            if line.startswith(b"CSeq:")
        )
        bye_cseq = next(
            int(line.split()[1])
            for line in writer.sent[-1].split(b"\r\n")
            if line.startswith(b"CSeq:")
        )
        assert bye_cseq > invite_cseq
        assert dialer._await_final_response.await_count == 2
        assert dialer.active_call is None
        assert dialer._pending_camera_count_target is None
        assert dialer._writer is None
        assert writer.closing is True
        assert all(sock.closed for sock in sockets)

    asyncio.run(exercise())


def test_adapter_cancellation_waits_for_written_message_terminal_result() -> None:
    async def exercise() -> None:
        command_written = asyncio.Event()
        terminal_result = asyncio.Event()
        commands = 0

        async def unlock_incoming(*_args: Any) -> bool:
            nonlocal commands
            commands += 1
            command_written.set()
            await terminal_result.wait()
            return True

        listener = SimpleNamespace(
            unlock_accepted_call=AsyncMock(side_effect=unlock_incoming)
        )
        dialer = SimpleNamespace(unlock_door=AsyncMock(return_value=True))
        runtime = _runtime(listener=listener, dialer=dialer)

        first = asyncio.create_task(runtime.async_unlock(object(), _door()))
        await command_written.wait()
        first.cancel()
        await asyncio.sleep(0)
        assert first.done() is False

        assert await runtime.async_unlock(object(), _door()) is False
        assert commands == 1
        listener.unlock_accepted_call.assert_awaited_once()
        dialer.unlock_door.assert_not_awaited()

        terminal_result.set()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert commands == 1

    asyncio.run(exercise())


@pytest.mark.parametrize(
    ("status", "challenge_header"),
    [
        ("401 Unauthorized", "WWW-Authenticate"),
        ("407 Proxy Authentication Required", "Proxy-Authenticate"),
    ],
)
def test_invite_auth_challenge_is_acked_before_retry_with_same_transaction(
    status: str,
    challenge_header: str,
) -> None:
    async def exercise() -> None:
        dialer = _dialer()
        dialer._local_ip = "10.0.0.5"
        dialer._local_port = 5555
        dialer._cseq = 10
        sent: list[tuple[str, str, list[str], str]] = []

        async def send_request(
            method: str,
            uri: str,
            headers: list[str],
            body: str = "",
        ) -> None:
            sent.append((method, uri, list(headers), body))

        dialer._send_request = send_request
        challenge = _dialer_response(
            status,
            ("To", "<sip:100000001@sip.example.invalid>;tag=challenge"),
            (
                challenge_header,
                'Digest realm="abb", nonce="nonce-a", qop="auth"',
            ),
        )
        success = _dialer_response(
            "200 OK",
            ("To", "<sip:100000001@sip.example.invalid>;tag=remote"),
            ("Contact", "<sip:100000001@192.0.2.99:5061;transport=tls>"),
            body=b"v=0\r\n",
        )
        dialer._await_final_response = AsyncMock(
            side_effect=[challenge, success]
        )

        await dialer._dial_locked(_door_object(), 4000, 4002)

        assert [event[0] for event in sent] == [
            "INVITE",
            "ACK",
            "INVITE",
            "ACK",
        ]
        first_invite = sent[0][2]
        challenge_ack = sent[1][2]
        assert _line_header(challenge_ack, "Via") == _line_header(
            first_invite, "Via"
        )
        assert _line_header(challenge_ack, "Call-ID") == _line_header(
            first_invite, "Call-ID"
        )
        assert _line_header(challenge_ack, "CSeq").split()[0] == (
            _line_header(first_invite, "CSeq").split()[0]
        )
        assert _line_header(challenge_ack, "CSeq").endswith(" ACK")
        assert int(_line_header(sent[2][2], "CSeq").split()[0]) == 11
        assert _line_header(sent[2][2], "Via") != _line_header(
            first_invite, "Via"
        )

    asyncio.run(exercise())


def test_final_non_2xx_invite_is_acked_before_failure_with_same_transaction() -> None:
    async def exercise() -> None:
        dialer = _dialer()
        dialer._local_ip = "10.0.0.5"
        dialer._local_port = 5555
        dialer._cseq = 21
        sent: list[tuple[str, str, list[str], str]] = []

        async def send_request(
            method: str,
            uri: str,
            headers: list[str],
            body: str = "",
        ) -> None:
            sent.append((method, uri, list(headers), body))

        dialer._send_request = send_request
        dialer._await_final_response = AsyncMock(
            return_value=_dialer_response(
                "486 Busy Here",
                ("To", "<sip:100000001@sip.example.invalid>;tag=busy"),
            )
        )

        with pytest.raises(RuntimeError, match="INVITE rejected"):
            await dialer._dial_locked(_door_object(), 4000, 4002)

        assert [event[0] for event in sent] == ["INVITE", "ACK"]
        invite_headers = sent[0][2]
        ack_headers = sent[1][2]
        assert _line_header(ack_headers, "Via") == _line_header(
            invite_headers, "Via"
        )
        assert _line_header(ack_headers, "Call-ID") == _line_header(
            invite_headers, "Call-ID"
        )
        assert _line_header(ack_headers, "CSeq") == "21 ACK"
        assert dialer._pending_camera_count_target is None

    asyncio.run(exercise())


@pytest.mark.parametrize(
    ("response_routes", "expected_route_set", "expected_target", "expected_routes"),
    [
        (
            (
                "<sip:edge.example.invalid;lr>",
                "<sip:core.example.invalid;lr>",
            ),
            (
                "<sip:core.example.invalid;lr>",
                "<sip:edge.example.invalid;lr>",
            ),
            "sip:100000001@192.0.2.99:5061;transport=tls",
            [
                "Route: <sip:core.example.invalid;lr>",
                "Route: <sip:edge.example.invalid;lr>",
            ],
        ),
        (
            (
                "<sip:edge.example.invalid;lr>",
                "<sip:strict-core.example.invalid>",
            ),
            (
                "<sip:strict-core.example.invalid>",
                "<sip:edge.example.invalid;lr>",
            ),
            "sip:strict-core.example.invalid",
            [
                "Route: <sip:edge.example.invalid;lr>",
                (
                    "Route: "
                    "<sip:100000001@192.0.2.99:5061;transport=tls>"
                ),
            ],
        ),
    ],
)
def test_uac_route_set_is_reversed_and_shared_by_ack_message_and_bye(
    response_routes: tuple[str, ...],
    expected_route_set: tuple[str, ...],
    expected_target: str,
    expected_routes: list[str],
) -> None:
    async def exercise() -> None:
        dialer = _dialer()
        dialer._writer = _FakeWriter()
        dialer._local_ip = "10.0.0.5"
        dialer._local_port = 5555
        dialer._cseq = 30
        sent: list[tuple[str, str, list[str], str]] = []

        async def send_request(
            method: str,
            uri: str,
            headers: list[str],
            body: str = "",
        ) -> None:
            sent.append((method, uri, list(headers), body))

        dialer._send_request = send_request
        invite_ok = _dialer_response(
            "200 OK",
            ("To", "<sip:100000001@sip.example.invalid>;tag=remote"),
            ("Contact", "<sip:100000001@192.0.2.99:5061;transport=tls>"),
            *(("Record-Route", route) for route in response_routes),
            body=b"v=0\r\n",
        )
        message_ok = _dialer_response("200 OK")
        bye_ok = _dialer_response("200 OK")
        dialer._await_final_response = AsyncMock(
            side_effect=[invite_ok, message_ok, bye_ok]
        )

        call = await dialer._dial_locked(_door_object(), 4000, 4002)
        assert call.route_set == expected_route_set
        response = await dialer.send_active_message(
            "1", call_id=call.call_id
        )
        assert response is message_ok
        await dialer.hangup(call_id=call.call_id)

        by_method = {event[0]: event for event in sent if event[0] != "INVITE"}
        assert set(by_method) == {"ACK", "MESSAGE", "BYE"}
        for method in ("ACK", "MESSAGE", "BYE"):
            _method, target, headers, _body = by_method[method]
            assert target == expected_target
            assert [
                header for header in headers if header.startswith("Route:")
            ] == expected_routes

    asyncio.run(exercise())


def test_connect_timeout_bounds_fallback_and_releases_guard_for_close() -> None:
    async def exercise() -> None:
        never_connected = asyncio.Event()

        async def open_connection_never_resolves(*_args: Any, **_kwargs: Any) -> Any:
            await never_connected.wait()
            raise AssertionError("unreachable")

        listener = SimpleNamespace(
            unlock_accepted_call=AsyncMock(return_value=None)
        )
        dialer = _dialer()
        runtime = _runtime(listener=listener, dialer=dialer)

        with (
            patch.object(DIALER, "SIP_CONNECT_TIMEOUT", 0.01),
            patch.object(
                DIALER.asyncio,
                "open_connection",
                side_effect=open_connection_never_resolves,
            ) as open_connection,
        ):
            assert await asyncio.wait_for(
                runtime.async_unlock(object(), _door()),
                timeout=0.2,
            ) is False
            assert runtime.unlock_adapter._inflight is False
            assert dialer._dialog_action_lock.locked() is False
            assert dialer._lock.locked() is False
            assert dialer._reader is None
            assert dialer._writer is None
            assert dialer._reader_task is None

            # A completed timeout must not leave the non-queue guard latched.
            assert await asyncio.wait_for(
                runtime.async_unlock(object(), _door()),
                timeout=0.2,
            ) is False
            assert open_connection.await_count == 2
            assert runtime.unlock_adapter._inflight is False

            # Integration unload delegates here; it must not wait behind a
            # leaked connect or dialog lock after the bounded failure.
            await asyncio.wait_for(dialer.close(), timeout=0.05)

    asyncio.run(exercise())


def test_write_timeout_resets_fallback_transport_and_releases_guard() -> None:
    async def exercise() -> None:
        listener = SimpleNamespace(
            unlock_accepted_call=AsyncMock(return_value=None)
        )
        dialer = _dialer()
        writer = _NeverDrainWriter()
        dialer._writer = writer
        dialer._reader = object()
        dialer._local_ip = "10.0.0.5"
        dialer._local_port = 5555
        dialer.ensure_connected = AsyncMock()
        runtime = _runtime(listener=listener, dialer=dialer)
        sockets = [_FakeDatagramSocket(4000), _FakeDatagramSocket(4002)]

        with (
            patch.object(DIALER, "SIP_WRITE_TIMEOUT", 0.01),
            patch.object(DIALER.socket, "socket", side_effect=sockets),
        ):
            assert await asyncio.wait_for(
                runtime.async_unlock(object(), _door()),
                timeout=0.2,
            ) is False

        assert len(writer.sent) == 1
        assert writer.sent[0].startswith(b"INVITE ")
        assert b"MESSAGE " not in writer.sent[0]
        assert runtime.unlock_adapter._inflight is False
        assert dialer._dialog_action_lock.locked() is False
        assert dialer._lock.locked() is False
        assert dialer._reader is None
        assert dialer._writer is None
        assert writer.closing is True
        assert all(sock.closed for sock in sockets)
        await asyncio.wait_for(dialer.close(), timeout=0.05)

    asyncio.run(exercise())


@pytest.mark.parametrize(
    ("to_header", "contact_header"),
    [
        (
            "<sip:100000001@sip.example.invalid>",
            "<sip:100000001@192.0.2.99:5061;transport=tls>",
        ),
        (
            "<sip:100000001@sip.example.invalid>;tag=remote",
            "",
        ),
    ],
    ids=["missing-to-tag", "missing-contact"],
)
def test_malformed_invite_200_is_acked_then_cleaned_without_message_or_call(
    to_header: str,
    contact_header: str,
) -> None:
    async def exercise() -> None:
        dialer = _dialer()
        writer = _FakeWriter()
        sockets = [_FakeDatagramSocket(4000), _FakeDatagramSocket(4002)]
        dialer._writer = writer
        dialer._reader = object()
        dialer._local_ip = "10.0.0.5"
        dialer._local_port = 5555
        dialer._cseq = 40
        dialer.ensure_connected = AsyncMock()
        sent: list[tuple[str, str, list[str], str]] = []

        async def send_request(
            method: str,
            uri: str,
            headers: list[str],
            body: str = "",
        ) -> None:
            sent.append((method, uri, list(headers), body))

        dialer._send_request = send_request
        response_headers = [("To", to_header)]
        if contact_header:
            response_headers.append(("Contact", contact_header))
        invite_ok = _dialer_response(
            "200 OK",
            *response_headers,
            body=b"v=0\r\n",
        )
        bye_ok = _dialer_response("200 OK")
        dialer._await_final_response = AsyncMock(
            side_effect=[invite_ok, bye_ok]
        )

        with (
            patch.object(DIALER.socket, "socket", side_effect=sockets),
            pytest.raises(
                RuntimeError,
                match="lacks a valid dialog tag or Contact",
            ),
        ):
            await dialer.unlock_door(_door_object(), "1")

        assert [event[0] for event in sent] == ["INVITE", "ACK", "BYE"]
        assert all(event[0] != "MESSAGE" for event in sent)
        assert dialer._await_final_response.await_count == 2
        assert dialer.active_call is None
        assert dialer._pending_camera_count_target is None
        assert dialer._reader is None
        assert dialer._writer is None
        assert dialer._reader_task is None
        assert dialer._dialog_action_lock.locked() is False
        assert dialer._lock.locked() is False
        assert writer.closing is True
        assert all(sock.closed for sock in sockets)

    asyncio.run(exercise())

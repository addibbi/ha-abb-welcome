"""Accepted-dialog M22401 unlock and SIP transaction contracts."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from conftest import load_modules

LISTENER = load_modules("sip_listener")["sip_listener"]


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


def _response(status: str, call_id: str, cseq: int, method: str = "MESSAGE") -> Any:
    return LISTENER._SipFrame(
        start_line=f"SIP/2.0 {status}",
        headers=[("Call-ID", call_id), ("CSeq", f"{cseq} {method}")],
        body=b"",
        raw=b"",
    )


def _listener_with_dialog(*, station_id: str = "100000001") -> tuple[Any, Any, Any]:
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
        call_id="accepted-call",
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
        ack_received=True,
    )
    dialog = LISTENER._AcceptedDialog(call=call, ack_received=True)
    # Keep construction compatible with the PR3 dialog while specifying the
    # PR4 state the in-dialog action needs.
    # Local and remote dialog CSeq spaces are independent.  The panel's
    # INVITE used 20; our first locally-originated request starts at 1.
    dialog.next_local_cseq = 1
    dialog.route_set = ()
    dialog.action_ready_event = asyncio.Event()
    dialog.action_ready_event.set()
    listener._accepted_dialogs[call.call_id] = dialog
    return listener, writer, dialog


def test_incoming_unlock_sends_one_correlated_message_and_keeps_dialog() -> None:
    async def exercise() -> None:
        listener, _writer, dialog = _listener_with_dialog()
        captured: list[tuple[Any, ...]] = []

        async def send_transaction(*args: Any) -> Any:
            captured.append(args)
            return _response(
                "200 OK",
                dialog.call.call_id,
                1,
            )

        listener._send_transaction = send_transaction

        assert await listener.unlock_accepted_call("100000001", "1") is True
        assert len(captured) == 1
        _reader, _writer, method, uri, headers, body, timeout = captured[0]
        assert method == "MESSAGE"
        assert uri == dialog.call.remote_contact
        assert body == "1"
        assert timeout == 3.0
        assert f"Call-ID: {dialog.call.call_id}" in headers
        assert "CSeq: 1 MESSAGE" in headers
        assert f"To: {dialog.call.from_header}" in headers
        assert f"Contact: {dialog.call.local_contact}" in headers
        assert listener._accepted_dialogs[dialog.call.call_id] is dialog
        assert dialog.ended_event.is_set() is False

    asyncio.run(exercise())


def test_conflicting_live_dialog_fails_closed_without_sip_write() -> None:
    async def exercise() -> None:
        listener, writer, _dialog = _listener_with_dialog(
            station_id="different-station"
        )
        calls = 0

        async def send_transaction(*_args: Any) -> Any:
            nonlocal calls
            calls += 1
            raise AssertionError("no MESSAGE is allowed for another station")

        listener._send_transaction = send_transaction

        assert await listener.unlock_accepted_call("100000001", "1") is False
        assert calls == 0
        assert writer.sent == []

    asyncio.run(exercise())


def test_no_live_dialog_returns_absent_without_sip_write() -> None:
    async def exercise() -> None:
        listener, writer, dialog = _listener_with_dialog()
        listener._accepted_dialogs.pop(dialog.call.call_id)

        async def unexpected_write(*_args: Any) -> Any:
            raise AssertionError("no MESSAGE is allowed without a dialog")

        listener._send_transaction = unexpected_write

        assert await listener.unlock_accepted_call("100000001", "1") is None
        assert writer.sent == []

    asyncio.run(exercise())


def test_timeout_is_uncertain_sends_once_and_does_not_end_dialog() -> None:
    async def exercise() -> None:
        listener, _writer, dialog = _listener_with_dialog()
        calls = 0

        async def timeout_once(*_args: Any) -> Any:
            nonlocal calls
            calls += 1
            raise TimeoutError("MESSAGE transaction timed out")

        listener._send_transaction = timeout_once

        assert await listener.unlock_accepted_call(
            "100000001", "1", timeout=0.01
        ) is False
        assert calls == 1
        assert listener._accepted_dialogs[dialog.call.call_id] is dialog
        assert dialog.ended_event.is_set() is False

    asyncio.run(exercise())


def test_cancelled_incoming_action_propagates_without_retry_or_dialog_teardown() -> None:
    async def exercise() -> None:
        listener, _writer, dialog = _listener_with_dialog()
        calls = 0

        async def cancelled(*_args: Any) -> Any:
            nonlocal calls
            calls += 1
            raise asyncio.CancelledError

        listener._send_transaction = cancelled

        with pytest.raises(asyncio.CancelledError):
            await listener.unlock_accepted_call("100000001", "1")
        assert calls == 1
        assert listener._accepted_dialogs[dialog.call.call_id] is dialog
        assert dialog.ended_event.is_set() is False

    asyncio.run(exercise())


def test_unlock_waits_for_accepted_dialog_handshake_before_message() -> None:
    async def exercise() -> None:
        listener, _writer, dialog = _listener_with_dialog()
        dialog.action_ready_event.clear()
        sent = asyncio.Event()

        async def send_transaction(*_args: Any) -> Any:
            sent.set()
            return _response(
                "200 OK",
                dialog.call.call_id,
                1,
            )

        listener._send_transaction = send_transaction
        action = asyncio.create_task(
            listener.unlock_accepted_call("100000001", "1")
        )
        await asyncio.sleep(0)
        assert action.done() is False
        assert sent.is_set() is False

        dialog.action_ready_event.set()
        assert await action is True
        assert sent.is_set() is True

    asyncio.run(exercise())


def test_transaction_response_key_is_call_id_cseq_and_method() -> None:
    async def exercise() -> None:
        listener = LISTENER.SipListener(
            "192.0.2.99", "user-a", "pass-a", "sip.example.invalid"
        )
        future = asyncio.get_running_loop().create_future()
        key = ("accepted-call", 21, "MESSAGE")
        listener._pending_transactions[key] = future

        assert listener._resolve_transaction_response(
            _response("200 OK", "other-call", 21)
        ) is False
        assert listener._resolve_transaction_response(
            _response("200 OK", "accepted-call", 22)
        ) is False
        assert listener._resolve_transaction_response(
            _response("200 OK", "accepted-call", 21, "BYE")
        ) is False
        assert future.done() is False

        assert listener._resolve_transaction_response(
            _response("100 Trying", "accepted-call", 21)
        ) is True
        assert future.done() is False
        final = _response("200 OK", "accepted-call", 21)
        assert listener._resolve_transaction_response(final) is True
        assert await future is final

    asyncio.run(exercise())


def test_dialog_end_fails_and_removes_pending_unlock_transaction() -> None:
    async def exercise() -> None:
        listener, _writer, dialog = _listener_with_dialog()
        future = asyncio.get_running_loop().create_future()
        key = (
            dialog.call.call_id,
            1,
            "MESSAGE",
        )
        listener._pending_transactions[key] = future

        listener._finish_accepted_dialog(dialog.call.call_id, "remote_bye")

        assert listener._pending_transactions == {}
        with pytest.raises(ConnectionError, match="remote_bye"):
            await future
        assert dialog.call.call_id not in listener._accepted_dialogs
        assert dialog.ended_event.is_set() is True

    asyncio.run(exercise())

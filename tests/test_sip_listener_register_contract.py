"""Offline concurrency and correlation contracts for SIP registration."""

from __future__ import annotations

import asyncio
from unittest.mock import patch

import pytest
from conftest import load_modules

LISTENER = load_modules("sip_listener")["sip_listener"]


def _header(headers: list[str], name: str) -> str:
    prefix = f"{name.lower()}:"
    for header in headers:
        if header.lower().startswith(prefix):
            return header.split(":", 1)[1].strip()
    return ""


def _request(method: str, call_id: str, cseq: int) -> object:
    start_line = f"{method} sip:ha@example.invalid SIP/2.0"
    headers = [
        ("Via", f"SIP/2.0/TLS panel.invalid;branch=z9hG4bK-{method.lower()}"),
        ("From", "<sip:panel@example.invalid>;tag=remote"),
        ("To", "<sip:ha@example.invalid>"),
        ("Call-ID", call_id),
        ("CSeq", f"{cseq} {method}"),
        ("Content-Length", "0"),
    ]
    raw_headers = "\r\n".join(f"{key}: {value}" for key, value in headers)
    raw = f"{start_line}\r\n{raw_headers}\r\n\r\n".encode()
    return LISTENER._SipFrame(
        start_line=start_line,
        headers=headers,
        body=b"",
        raw=raw,
    )


def _response(
    call_id: str,
    cseq: str,
    *,
    expires: int = 600,
) -> object:
    start_line = "SIP/2.0 200 OK"
    headers = [
        ("Call-ID", call_id),
        ("CSeq", cseq),
        ("Expires", str(expires)),
        ("Content-Length", "0"),
    ]
    raw_headers = "\r\n".join(f"{key}: {value}" for key, value in headers)
    raw = f"{start_line}\r\n{raw_headers}\r\n\r\n".encode()
    return LISTENER._SipFrame(
        start_line=start_line,
        headers=headers,
        body=b"",
        raw=raw,
    )


def _listener() -> object:
    return LISTENER.SipListener(
        host="192.0.2.10",
        username="ha",
        password="secret",
        domain="example.invalid",
    )


def test_register_correlates_call_id_and_cseq_without_losing_requests() -> None:
    """Interleaved traffic is dispatched while REGISTER waits for its reply."""

    async def scenario() -> None:
        listener = _listener()
        sent: list[list[str]] = []
        queued: list[object] = []
        dispatched: list[str] = []

        async def fake_send(_writer, method, _uri, headers, _body):
            assert method == "REGISTER"
            sent.append(list(headers))

        async def fake_read(_reader):
            if not queued:
                call_id = _header(sent[0], "Call-ID")
                cseq = _header(sent[0], "CSeq")
                cseq_number = int(cseq.split()[0])
                queued.extend(
                    [
                        _request("INVITE", "ring-1", 1),
                        _response("another-transaction", cseq, expires=17),
                        _request("OPTIONS", "keepalive-1", 2),
                        _response(
                            call_id,
                            f"{cseq_number + 1} REGISTER",
                            expires=23,
                        ),
                        _response(call_id, cseq, expires=137),
                    ]
                )
            return queued.pop(0)

        async def fake_dispatch(frame, _writer, _local_ip, _local_port):
            if not frame.is_response:
                dispatched.append(frame.method)

        listener._send_request = fake_send
        listener._read_frame = fake_read
        listener._dispatch = fake_dispatch

        cseq, granted = await listener._do_register(
            object(), object(), "192.0.2.20", 5061, 7, 600
        )

        assert cseq == 7
        assert granted == 137
        assert dispatched == ["INVITE", "OPTIONS"]
        assert not queued

    asyncio.run(scenario())


class _Writer:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        return None

    def is_closing(self) -> bool:
        return self.closed

    def get_extra_info(self, name: str):
        if name == "sockname":
            return ("192.0.2.20", 5061)
        if name == "peername":
            return ("192.0.2.10", 5061)
        return None


def test_stop_deregisters_without_starting_a_second_socket_read() -> None:
    """The listener socket must have exactly one read owner during shutdown."""

    async def scenario() -> None:
        listener = _listener()
        reader = object()
        writer = _Writer()

        sent: list[list[str]] = []
        steady_state_read_started = asyncio.Event()
        active_reads = 0
        max_active_reads = 0
        initial_register_answered = False

        async def fake_send(_writer, method, _uri, headers, _body):
            assert method == "REGISTER"
            sent.append(list(headers))

        async def fake_read(_reader):
            nonlocal active_reads, max_active_reads, initial_register_answered
            active_reads += 1
            max_active_reads = max(max_active_reads, active_reads)
            try:
                headers = sent[-1] if sent else []
                call_id = _header(headers, "Call-ID")
                cseq = _header(headers, "CSeq")
                if not initial_register_answered:
                    initial_register_answered = True
                    return _response(call_id, cseq, expires=600)
                if _header(headers, "Expires") == "0":
                    return _response(call_id, cseq, expires=0)

                # This is the steady-state socket read. stop() must first wake
                # and cancel it, then let the same owner task de-register.
                steady_state_read_started.set()
                await asyncio.Event().wait()
                raise AssertionError("unreachable")
            finally:
                active_reads -= 1

        async def fake_open_connection(*_args, **_kwargs):
            return reader, writer

        listener._send_request = fake_send
        listener._read_frame = fake_read
        with patch.object(LISTENER.asyncio, "open_connection", fake_open_connection):
            listener._task = asyncio.create_task(
                listener._connect_register_and_read()
            )
            await steady_state_read_started.wait()
            await asyncio.wait_for(listener.stop(), timeout=1.0)

        assert max_active_reads == 1
        assert any(_header(headers, "Expires") == "0" for headers in sent)
        assert writer.closed

    asyncio.run(scenario())


@pytest.mark.parametrize("granted", [1, 10, 14])
def test_short_register_refresh_is_strictly_inside_granted_window(
    granted: int,
) -> None:
    interval = LISTENER._refresh_interval(granted)

    assert 0 < interval < granted

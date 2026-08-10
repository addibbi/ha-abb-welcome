"""Protocol contracts for RTSP track and interleaved-channel negotiation."""

from __future__ import annotations

import asyncio
import importlib.util
import struct
import sys
from pathlib import Path

import pytest

_FILE = (
    Path(__file__).resolve().parent.parent
    / "custom_components"
    / "abb_welcome"
    / "rtsp_server.py"
)

_spec = importlib.util.spec_from_file_location("abb_rtsp_negotiation", _FILE)
assert _spec is not None and _spec.loader is not None
rtsp_server = importlib.util.module_from_spec(_spec)
sys.modules["abb_rtsp_negotiation"] = rtsp_server
_spec.loader.exec_module(rtsp_server)


async def _read_response(
    reader: asyncio.StreamReader,
) -> tuple[str, dict[str, str], bytes]:
    header = await reader.readuntil(b"\r\n\r\n")
    lines = header.decode().split("\r\n")
    headers = {
        key.strip().lower(): value.strip()
        for line in lines[1:]
        if ":" in line
        for key, value in [line.split(":", 1)]
    }
    content_length = int(headers.get("content-length", "0"))
    body = await reader.readexactly(content_length) if content_length else b""
    return lines[0], headers, body


async def _send_request(
    writer: asyncio.StreamWriter,
    reader: asyncio.StreamReader,
    request: str,
) -> tuple[str, dict[str, str], bytes]:
    writer.write(request.encode())
    await writer.drain()
    return await _read_response(reader)


async def _read_interleaved(
    reader: asyncio.StreamReader,
) -> tuple[int, bytes]:
    marker, channel, length = struct.unpack("!cBH", await reader.readexactly(4))
    assert marker == b"$"
    return channel, await reader.readexactly(length)


async def _start_server() -> tuple[object, asyncio.Future[object]]:
    played: asyncio.Future[object] = asyncio.get_running_loop().create_future()

    async def on_describe() -> str:
        return "v=0\r\n"

    async def on_play(session: object) -> None:
        if not played.done():
            played.set_result(session)

    async def on_teardown(_session: object) -> None:
        return None

    server = rtsp_server.RtspServer(
        host="127.0.0.1",
        on_describe=on_describe,
        on_play=on_play,
        on_teardown=on_teardown,
    )
    await server.start()
    return server, played


async def _exercise_negotiated_channels() -> None:
    server, played = await _start_server()
    reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
    base = server.url
    try:
        # Audio is deliberately SETUP first and uses a non-standard pair. The
        # track URL, rather than SETUP order or channel numbers, owns mapping.
        status, headers, _ = await _send_request(
            writer,
            reader,
            f"SETUP {base}trackID=1 RTSP/1.0\r\n"
            "CSeq: 1\r\n"
            "Transport: rtp/avp/tcp;unicast;interleaved=8-9\r\n\r\n",
        )
        assert status == "RTSP/1.0 200 OK"
        assert headers["transport"].endswith("interleaved=8-9")
        session_id = headers["session"].split(";", 1)[0]

        status, headers, _ = await _send_request(
            writer,
            reader,
            f"SETUP {base}trackID=0 RTSP/1.0\r\n"
            "CSeq: 2\r\n"
            f"Session: {session_id}\r\n"
            "Transport: RTP/AVP/TCP;unicast;interleaved=4-5\r\n\r\n",
        )
        assert status == "RTSP/1.0 200 OK"
        assert headers["transport"].endswith("interleaved=4-5")

        status, _, _ = await _send_request(
            writer,
            reader,
            f"PLAY {base} RTSP/1.0\r\n"
            "CSeq: 3\r\n"
            f"Session: {session_id}\r\n\r\n",
        )
        assert status == "RTSP/1.0 200 OK"
        session = await asyncio.wait_for(played, timeout=1)
        assert session.video_channels == (4, 5)
        assert session.audio_channels == (8, 9)

        assert session.push_video_rtp(b"video") is True
        assert await _read_interleaved(reader) == (4, b"video")
        assert session.push_video_rtcp(b"video-rtcp") is True
        assert await _read_interleaved(reader) == (5, b"video-rtcp")
        assert session.push_audio_rtp(b"audio") is True
        assert await _read_interleaved(reader) == (8, b"audio")
        assert session.push_audio_rtcp(b"audio-rtcp") is True
        assert await _read_interleaved(reader) == (9, b"audio-rtcp")
    finally:
        writer.close()
        await writer.wait_closed()
        await server.stop()


def test_setup_and_play_use_track_owned_negotiated_channels() -> None:
    asyncio.run(_exercise_negotiated_channels())


@pytest.mark.parametrize(
    ("track_path", "expected_status"),
    [
        ("trackID=0", "RTSP/1.0 200 OK"),
        ("TRACKID=1", "RTSP/1.0 200 OK"),
        ("stream?trackID=0", "RTSP/1.0 200 OK"),
        ("trackID=2", "RTSP/1.0 459 Aggregate Operation Not Allowed"),
        ("trackID=999", "RTSP/1.0 459 Aggregate Operation Not Allowed"),
        ("trackID=999x", "RTSP/1.0 459 Aggregate Operation Not Allowed"),
        ("trackID=abc", "RTSP/1.0 459 Aggregate Operation Not Allowed"),
        ("notvideo", "RTSP/1.0 459 Aggregate Operation Not Allowed"),
        ("?trackID=2#fragment", "RTSP/1.0 459 Aggregate Operation Not Allowed"),
    ],
    ids=(
        "video",
        "audio-case-insensitive",
        "query",
        "unknown",
        "large-unknown",
        "malformed-suffix",
        "non-numeric",
        "substring-label",
        "unsupported-with-fragment",
    ),
)
def test_setup_validates_explicit_track_urls(
    track_path: str,
    expected_status: str,
) -> None:
    async def _exercise() -> None:
        server, _played = await _start_server()
        reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
        try:
            status, _, _ = await _send_request(
                writer,
                reader,
                f"SETUP {server.url}{track_path} RTSP/1.0\r\n"
                "CSeq: 1\r\n"
                "Transport: RTP/AVP/TCP;unicast;interleaved=20-21\r\n\r\n",
            )
            assert status == expected_status
        finally:
            writer.close()
            await writer.wait_closed()
            await server.stop()

    asyncio.run(_exercise())


@pytest.mark.parametrize(
    "transport",
    [
        "XRTP/AVP/TCPX;unicast;interleaved=4-5",
        "RTP/AVP/UDP;unicast;interleaved=4-5",
        "RTP/AVP/TCP;unicast;interleaved=bad",
        "RTP/AVP/TCP;unicast;interleaved=4",
        "RTP/AVP/TCP;unicast;interleaved=4-5-6",
        "RTP/AVP/TCP;unicast;interleaved=4-5;interleaved=6-7",
        "RTP/AVP/TCP;unicast, RTP/AVP/UDP;unicast",
    ],
)
def test_setup_rejects_malformed_or_ambiguous_transport(transport: str) -> None:
    async def _exercise() -> None:
        server, _played = await _start_server()
        reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
        try:
            status, _, _ = await _send_request(
                writer,
                reader,
                f"SETUP {server.url}trackID=0 RTSP/1.0\r\n"
                "CSeq: 1\r\n"
                f"Transport: {transport}\r\n\r\n",
            )
            assert status == "RTSP/1.0 461 Unsupported Transport"
            assert server.session_count == 0
        finally:
            writer.close()
            await writer.wait_closed()
            await server.stop()

    asyncio.run(_exercise())


def test_invalid_first_setup_cannot_open_an_empty_play_session() -> None:
    async def _exercise() -> None:
        server, played = await _start_server()
        reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
        try:
            setup_status, _, _ = await _send_request(
                writer,
                reader,
                f"SETUP {server.url}trackID=999 RTSP/1.0\r\n"
                "CSeq: 1\r\n"
                "Transport: RTP/AVP/TCP;unicast;interleaved=4-5\r\n\r\n",
            )
            assert setup_status == "RTSP/1.0 459 Aggregate Operation Not Allowed"
            assert server.session_count == 0

            play_status, _, _ = await _send_request(
                writer,
                reader,
                f"PLAY {server.url} RTSP/1.0\r\nCSeq: 2\r\n\r\n",
            )
            assert play_status == "RTSP/1.0 454 Session Not Found"
            assert not played.done()
        finally:
            writer.close()
            await writer.wait_closed()
            await server.stop()

    asyncio.run(_exercise())


def test_stateful_requests_require_the_exact_rtsp_session_token() -> None:
    async def _exercise() -> None:
        server, played = await _start_server()
        reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
        try:
            keepalive_status, keepalive_headers, _ = await _send_request(
                writer,
                reader,
                f"GET_PARAMETER {server.url} RTSP/1.0\r\nCSeq: 0\r\n\r\n",
            )
            assert keepalive_status == "RTSP/1.0 200 OK"
            assert "session" not in keepalive_headers

            unknown_status, _, _ = await _send_request(
                writer,
                reader,
                f"SETUP {server.url}trackID=0 RTSP/1.0\r\n"
                "CSeq: 1\r\n"
                "Session: attacker-token\r\n"
                "Transport: RTP/AVP/TCP;unicast;interleaved=4-5\r\n\r\n",
            )
            assert unknown_status == "RTSP/1.0 454 Session Not Found"
            assert server.session_count == 0

            setup_status, setup_headers, _ = await _send_request(
                writer,
                reader,
                f"SETUP {server.url}trackID=0 RTSP/1.0\r\n"
                "CSeq: 2\r\n"
                "Transport: RTP/AVP/TCP;unicast;interleaved=4-5\r\n\r\n",
            )
            assert setup_status == "RTSP/1.0 200 OK"
            session_id = setup_headers["session"].split(";", 1)[0]

            for cseq, session_header in ((3, ""), (4, "wrong-session")):
                extra_header = (
                    f"Session: {session_header}\r\n" if session_header else ""
                )
                status, _, _ = await _send_request(
                    writer,
                    reader,
                    f"SETUP {server.url}trackID=1 RTSP/1.0\r\n"
                    f"CSeq: {cseq}\r\n"
                    f"{extra_header}"
                    "Transport: RTP/AVP/TCP;unicast;interleaved=8-9\r\n\r\n",
                )
                assert status == "RTSP/1.0 454 Session Not Found"
            session = server._sessions[session_id]
            assert session.audio_channels is None

            audio_status, _, _ = await _send_request(
                writer,
                reader,
                f"SETUP {server.url}trackID=1 RTSP/1.0\r\n"
                "CSeq: 5\r\n"
                f"Session: {session_id};timeout=60\r\n"
                "Transport: RTP/AVP/TCP;unicast;interleaved=8-9\r\n\r\n",
            )
            assert audio_status == "RTSP/1.0 200 OK"
            assert session.audio_channels == (8, 9)

            for cseq, session_header in ((6, ""), (7, "wrong-session")):
                extra_header = (
                    f"Session: {session_header}\r\n" if session_header else ""
                )
                status, _, _ = await _send_request(
                    writer,
                    reader,
                    f"PLAY {server.url} RTSP/1.0\r\n"
                    f"CSeq: {cseq}\r\n{extra_header}\r\n",
                )
                assert status == "RTSP/1.0 454 Session Not Found"
                assert not played.done()

            play_status, _, _ = await _send_request(
                writer,
                reader,
                f"PLAY {server.url} RTSP/1.0\r\n"
                "CSeq: 8\r\n"
                f"Session: {session_id}\r\n\r\n",
            )
            assert play_status == "RTSP/1.0 200 OK"
            assert await asyncio.wait_for(played, timeout=1) is session

            bad_keepalive, _, _ = await _send_request(
                writer,
                reader,
                f"GET_PARAMETER {server.url} RTSP/1.0\r\n"
                "CSeq: 9\r\nSession: wrong-session\r\n\r\n",
            )
            assert bad_keepalive == "RTSP/1.0 454 Session Not Found"

            for cseq, session_header in ((10, ""), (11, "wrong-session")):
                extra_header = (
                    f"Session: {session_header}\r\n" if session_header else ""
                )
                status, _, _ = await _send_request(
                    writer,
                    reader,
                    f"TEARDOWN {server.url} RTSP/1.0\r\n"
                    f"CSeq: {cseq}\r\n{extra_header}\r\n",
                )
                assert status == "RTSP/1.0 454 Session Not Found"
                assert server.session_count == 1

            teardown_status, _, _ = await _send_request(
                writer,
                reader,
                f"TEARDOWN {server.url} RTSP/1.0\r\n"
                "CSeq: 12\r\n"
                f"Session: {session_id}\r\n\r\n",
            )
            assert teardown_status == "RTSP/1.0 200 OK"
        finally:
            writer.close()
            await writer.wait_closed()
            await server.stop()

    asyncio.run(_exercise())


@pytest.mark.parametrize("termination", ["eof", "teardown"])
def test_disconnect_cancels_pending_play_before_teardown(termination: str) -> None:
    async def _exercise() -> None:
        play_started = asyncio.Event()
        play_cancelled = asyncio.Event()
        torn_down = asyncio.Event()

        async def on_describe() -> str:
            return "v=0\r\n"

        async def on_play(_session: object) -> None:
            play_started.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                play_cancelled.set()
                raise

        async def on_teardown(_session: object) -> None:
            assert play_cancelled.is_set()
            torn_down.set()

        server = rtsp_server.RtspServer(
            host="127.0.0.1",
            on_describe=on_describe,
            on_play=on_play,
            on_teardown=on_teardown,
        )
        await server.start()
        reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
        try:
            setup_status, setup_headers, _ = await _send_request(
                writer,
                reader,
                f"SETUP {server.url}trackID=0 RTSP/1.0\r\n"
                "CSeq: 1\r\n"
                "Transport: RTP/AVP/TCP;unicast;interleaved=4-5\r\n\r\n",
            )
            assert setup_status == "RTSP/1.0 200 OK"
            session_id = setup_headers["session"].split(";", 1)[0]
            play_status, _, _ = await _send_request(
                writer,
                reader,
                f"PLAY {server.url} RTSP/1.0\r\n"
                "CSeq: 2\r\n"
                f"Session: {session_id}\r\n\r\n",
            )
            assert play_status == "RTSP/1.0 200 OK"
            await asyncio.wait_for(play_started.wait(), timeout=1)

            if termination == "teardown":
                teardown_status, _, _ = await _send_request(
                    writer,
                    reader,
                    f"TEARDOWN {server.url} RTSP/1.0\r\n"
                    "CSeq: 3\r\n"
                    f"Session: {session_id}\r\n\r\n",
                )
                assert teardown_status == "RTSP/1.0 200 OK"
            else:
                writer.close()
                await writer.wait_closed()

            await asyncio.wait_for(play_cancelled.wait(), timeout=1)
            await asyncio.wait_for(torn_down.wait(), timeout=1)
            assert server.session_count == 0
        finally:
            writer.close()
            await writer.wait_closed()
            await server.stop()

    asyncio.run(_exercise())


@pytest.mark.parametrize(
    ("first_channels", "second_channels"),
    [
        ("4-4", None),
        ("256-257", None),
        ("4-5", "5-6"),
        ("4-5", "4-5"),
    ],
    ids=("same-channel", "outside-byte-range", "overlap", "duplicate-pair"),
)
def test_setup_rejects_invalid_or_conflicting_channel_pairs(
    first_channels: str,
    second_channels: str | None,
) -> None:
    async def _exercise() -> None:
        server, _played = await _start_server()
        reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
        try:
            first_status, first_headers, _ = await _send_request(
                writer,
                reader,
                f"SETUP {server.url}trackID=0 RTSP/1.0\r\n"
                "CSeq: 1\r\n"
                "Transport: RTP/AVP/TCP;unicast;"
                f"interleaved={first_channels}\r\n\r\n",
            )
            if second_channels is None:
                assert first_status == "RTSP/1.0 461 Unsupported Transport"
                return

            assert first_status == "RTSP/1.0 200 OK"
            session_id = first_headers["session"].split(";", 1)[0]
            second_status, _, _ = await _send_request(
                writer,
                reader,
                f"SETUP {server.url}trackID=1 RTSP/1.0\r\n"
                "CSeq: 2\r\n"
                f"Session: {session_id}\r\n"
                "Transport: RTP/AVP/TCP;unicast;"
                f"interleaved={second_channels}\r\n\r\n",
            )
            assert second_status == "RTSP/1.0 461 Unsupported Transport"
        finally:
            writer.close()
            await writer.wait_closed()
            await server.stop()

    asyncio.run(_exercise())

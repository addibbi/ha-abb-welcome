"""Offline RTSP contracts for the ONVIF audio backchannel."""

from __future__ import annotations

import asyncio
import importlib.util
import struct
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

_FILE = (
    Path(__file__).resolve().parent.parent
    / "custom_components"
    / "abb_welcome"
    / "rtsp_server.py"
)
_ONVIF_BACKCHANNEL = "www.onvif.org/ver20/backchannel"

_spec = importlib.util.spec_from_file_location("abb_rtsp_onvif_contract", _FILE)
assert _spec is not None and _spec.loader is not None
rtsp_server = importlib.util.module_from_spec(_spec)
sys.modules["abb_rtsp_onvif_contract"] = rtsp_server
_spec.loader.exec_module(rtsp_server)


async def _read_response(
    reader: asyncio.StreamReader,
) -> tuple[str, dict[str, str], bytes]:
    header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=1)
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


async def _request(
    writer: asyncio.StreamWriter,
    reader: asyncio.StreamReader,
    request: str,
) -> tuple[str, dict[str, str], bytes]:
    writer.write(request.encode())
    await writer.drain()
    return await _read_response(reader)


def _source_sdp() -> str:
    return "\r\n".join(
        (
            "v=0",
            "o=abb 1 1 IN IP4 127.0.0.1",
            "s=ABB Welcome",
            "t=0 0",
            "m=video 0 RTP/AVP 96",
            "a=rtpmap:96 H264/90000",
            "a=control:trackID=0",
            "m=audio 0 RTP/AVP 8",
            "a=rtpmap:8 PCMA/8000",
            "a=control:trackID=1",
            "",
        )
    )


def _ignore_backchannel(_session: object, _pcma: bytes) -> None:
    """Advertise support without observing decoded backchannel frames."""


async def _start_server(
    on_backchannel: Callable[[object, bytes], None] | None = _ignore_backchannel,
) -> tuple[object, asyncio.Event, list[object], list[object]]:
    played = asyncio.Event()
    play_sessions: list[object] = []
    teardown_sessions: list[object] = []

    async def on_describe() -> str:
        return _source_sdp()

    async def on_play(session: object) -> None:
        play_sessions.append(session)
        played.set()

    async def on_teardown(session: object) -> None:
        teardown_sessions.append(session)

    server = rtsp_server.RtspServer(
        host="127.0.0.1",
        on_describe=on_describe,
        on_play=on_play,
        on_teardown=on_teardown,
        on_backchannel=on_backchannel,
    )
    await server.start()
    return server, played, play_sessions, teardown_sessions


def _media_sections(sdp: str) -> list[list[str]]:
    sections: list[list[str]] = []
    for line in sdp.replace("\r\n", "\n").splitlines():
        if line.startswith("m="):
            sections.append([line])
        elif sections:
            sections[-1].append(line)
    return sections


def _rtp_packet(
    payload: bytes,
    *,
    payload_type: int = 8,
    version: int = 2,
    csrcs: tuple[int, ...] = (),
    extension: bytes | None = None,
    padding: int = 0,
) -> bytes:
    if extension is not None and len(extension) % 4:
        raise ValueError("RTP extension must contain whole 32-bit words")
    first = (version & 0x03) << 6
    if padding:
        first |= 0x20
    if extension is not None:
        first |= 0x10
    first |= len(csrcs) & 0x0F
    packet = bytearray(
        struct.pack(
            "!BBHII",
            first,
            payload_type & 0x7F,
            7,
            800,
            0x10203040,
        )
    )
    for csrc in csrcs:
        packet.extend(struct.pack("!I", csrc))
    if extension is not None:
        packet.extend(struct.pack("!HH", 0xBEDE, len(extension) // 4))
        packet.extend(extension)
    packet.extend(payload)
    if padding:
        packet.extend(bytes(padding - 1))
        packet.append(padding)
    return bytes(packet)


def _interleaved(channel: int, payload: bytes) -> bytes:
    return struct.pack("!cBH", b"$", channel, len(payload)) + payload


async def _describe(
    server: object,
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    *,
    require: str | None,
    cseq: int = 1,
) -> tuple[str, dict[str, str], bytes]:
    require_header = f"Require: {require}\r\n" if require is not None else ""
    return await _request(
        writer,
        reader,
        f"DESCRIBE {server.url} RTSP/1.0\r\n"
        f"CSeq: {cseq}\r\n"
        f"{require_header}"
        "Accept: application/sdp\r\n\r\n",
    )


async def _setup(
    server: object,
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    *,
    track: str,
    channels: str,
    cseq: int,
    session_id: str | None = None,
    require: str | None = None,
) -> tuple[str, dict[str, str], bytes]:
    session_header = f"Session: {session_id}\r\n" if session_id else ""
    require_header = f"Require: {require}\r\n" if require else ""
    return await _request(
        writer,
        reader,
        f"SETUP {server.url}{track} RTSP/1.0\r\n"
        f"CSeq: {cseq}\r\n"
        f"{session_header}{require_header}"
        "Transport: RTP/AVP/TCP;unicast;"
        f"interleaved={channels}\r\n\r\n",
    )


async def _play(
    server: object,
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    session_id: str,
    *,
    cseq: int,
) -> tuple[str, dict[str, str], bytes]:
    return await _request(
        writer,
        reader,
        f"PLAY {server.url} RTSP/1.0\r\nCSeq: {cseq}\r\nSession: {session_id}\r\n\r\n",
    )


async def _probe_after_frames(
    server: object,
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    session_id: str,
    frames: bytes,
    *,
    cseq: int,
) -> None:
    # A real go2rtc connection multiplexes client RTP and RTSP control on the
    # same byte stream.  Coalescing both in one write makes the framing contract
    # explicit and guards against a line-based parser consuming the '$' frame.
    writer.write(
        frames
        + (
            f"GET_PARAMETER {server.url} RTSP/1.0\r\n"
            f"CSeq: {cseq}\r\n"
            f"Session: {session_id}\r\n\r\n"
        ).encode()
    )
    await writer.drain()
    status, headers, _ = await _read_response(reader)
    assert status == "RTSP/1.0 200 OK"
    assert headers["cseq"] == str(cseq)


def test_describe_negotiates_directional_onvif_backchannel_sdp() -> None:
    async def _exercise() -> None:
        server, _played, _play_sessions, _teardowns = await _start_server()
        reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
        try:
            status, _, body = await _describe(
                server,
                reader,
                writer,
                require=_ONVIF_BACKCHANNEL,
            )
            assert status == "RTSP/1.0 200 OK"
            sections = _media_sections(body.decode())
            assert len(sections) == 3

            video, outgoing_audio, backchannel = sections
            assert video[0].startswith("m=video ")
            assert "a=control:trackID=0" in video
            assert "a=recvonly" in video
            assert outgoing_audio[0].startswith("m=audio ")
            assert "a=control:trackID=1" in outgoing_audio
            assert "a=recvonly" in outgoing_audio
            assert backchannel[0] == "m=audio 0 RTP/AVP 8"
            assert "a=rtpmap:8 PCMA/8000" in backchannel
            assert "a=control:trackID=2" in backchannel
            assert "a=sendonly" in backchannel

            plain_status, _, plain_body = await _describe(
                server,
                reader,
                writer,
                require=None,
                cseq=2,
            )
            assert plain_status == "RTSP/1.0 200 OK"
            assert "trackID=2" not in plain_body.decode()
            assert "a=sendonly" not in plain_body.decode()
        finally:
            writer.close()
            await writer.wait_closed()
            await server.stop()

    asyncio.run(_exercise())


@pytest.mark.parametrize("method", ["OPTIONS", "DESCRIBE", "SETUP"])
def test_unknown_require_option_is_rejected_with_551(method: str) -> None:
    async def _exercise() -> None:
        server, _played, _play_sessions, _teardowns = await _start_server()
        reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
        try:
            suffix = (
                "Transport: RTP/AVP/TCP;unicast;interleaved=0-1\r\n"
                if method == "SETUP"
                else ""
            )
            target = f"{server.url}trackID=0" if method == "SETUP" else server.url
            status, headers, _ = await _request(
                writer,
                reader,
                f"{method} {target} RTSP/1.0\r\n"
                "CSeq: 1\r\n"
                f"Require: {_ONVIF_BACKCHANNEL}, example.invalid/option\r\n"
                f"{suffix}\r\n",
            )
            assert status == "RTSP/1.0 551 Option Not Supported"
            assert headers["unsupported"] == "example.invalid/option"
            assert server.session_count == 0
        finally:
            writer.close()
            await writer.wait_closed()
            await server.stop()

    asyncio.run(_exercise())


def test_go2rtc_can_omit_require_after_successful_describe() -> None:
    async def _exercise() -> None:
        server, played, play_sessions, teardowns = await _start_server()
        reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
        try:
            describe_status, _, _ = await _describe(
                server,
                reader,
                writer,
                require=_ONVIF_BACKCHANNEL,
            )
            assert describe_status == "RTSP/1.0 200 OK"

            first_status, first_headers, _ = await _setup(
                server,
                reader,
                writer,
                track="trackID=0",
                channels="0-1",
                cseq=2,
            )
            assert first_status == "RTSP/1.0 200 OK"
            session_id = first_headers["session"].split(";", 1)[0]

            audio_status, _, _ = await _setup(
                server,
                reader,
                writer,
                track="trackID=1",
                channels="2-3",
                cseq=3,
                session_id=session_id,
            )
            assert audio_status == "RTSP/1.0 200 OK"
            backchannel_status, backchannel_headers, _ = await _setup(
                server,
                reader,
                writer,
                track="trackID=2",
                channels="4-5",
                cseq=4,
                session_id=session_id,
            )
            assert backchannel_status == "RTSP/1.0 200 OK"
            assert backchannel_headers["transport"].endswith("interleaved=4-5")

            play_status, _, _ = await _play(
                server,
                reader,
                writer,
                session_id,
                cseq=5,
            )
            assert play_status == "RTSP/1.0 200 OK"
            await asyncio.wait_for(played.wait(), timeout=1)
            assert len(play_sessions) == 1
            session = play_sessions[0]
            assert session.video_channels == (0, 1)
            assert session.audio_channels == (2, 3)
            assert session.backchannel_channels == (4, 5)

            teardown_status, _, _ = await _request(
                writer,
                reader,
                f"TEARDOWN {server.url} RTSP/1.0\r\n"
                "CSeq: 6\r\n"
                f"Session: {session_id}\r\n\r\n",
            )
            assert teardown_status == "RTSP/1.0 200 OK"
            await asyncio.wait_for(
                _wait_until(lambda: len(teardowns) == 1),
                timeout=1,
            )
            assert teardowns == [session]
        finally:
            writer.close()
            await writer.wait_closed()
            await server.stop()

    asyncio.run(_exercise())


async def _wait_until(predicate: Callable[[], bool]) -> None:
    while not predicate():
        await asyncio.sleep(0)


@pytest.mark.parametrize(
    ("track", "expected_status"),
    [
        ("trackID=2", "RTSP/1.0 455 Method Not Valid in This State"),
        ("trackID=20", "RTSP/1.0 459 Aggregate Operation Not Allowed"),
        ("trackID=2x", "RTSP/1.0 459 Aggregate Operation Not Allowed"),
        (
            "path?trackID=2&trackID=0",
            "RTSP/1.0 459 Aggregate Operation Not Allowed",
        ),
    ],
)
def test_backchannel_setup_is_fail_closed_without_prior_negotiation(
    track: str,
    expected_status: str,
) -> None:
    async def _exercise() -> None:
        server, _played, _play_sessions, _teardowns = await _start_server()
        reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
        try:
            status, _, _ = await _setup(
                server,
                reader,
                writer,
                track=track,
                channels="4-5",
                cseq=1,
            )
            assert status == expected_status
            assert server.session_count == 0
        finally:
            writer.close()
            await writer.wait_closed()
            await server.stop()

    asyncio.run(_exercise())


def test_backchannel_channels_must_be_distinct_from_outgoing_tracks() -> None:
    async def _exercise() -> None:
        server, _played, _play_sessions, _teardowns = await _start_server()
        reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
        try:
            assert (
                await _describe(
                    server,
                    reader,
                    writer,
                    require=_ONVIF_BACKCHANNEL,
                )
            )[0] == "RTSP/1.0 200 OK"
            status, headers, _ = await _setup(
                server,
                reader,
                writer,
                track="trackID=0",
                channels="0-1",
                cseq=2,
            )
            assert status == "RTSP/1.0 200 OK"
            session_id = headers["session"].split(";", 1)[0]

            overlap_status, _, _ = await _setup(
                server,
                reader,
                writer,
                track="trackID=2",
                channels="1-2",
                cseq=3,
                session_id=session_id,
            )
            assert overlap_status == "RTSP/1.0 461 Unsupported Transport"
            assert server._sessions[session_id].backchannel_channels is None

            valid_status, _, _ = await _setup(
                server,
                reader,
                writer,
                track="trackID=2",
                channels="4-5",
                cseq=4,
                session_id=session_id,
            )
            assert valid_status == "RTSP/1.0 200 OK"
        finally:
            writer.close()
            await writer.wait_closed()
            await server.stop()

    asyncio.run(_exercise())


def test_only_valid_post_play_pcma_rtp_reaches_backchannel_callback() -> None:
    async def _exercise() -> None:
        received: list[tuple[object, bytes]] = []

        def on_backchannel(session: object, pcma: bytes) -> None:
            received.append((session, pcma))

        server, played, play_sessions, _teardowns = await _start_server(
            on_backchannel,
        )
        reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
        try:
            assert (
                await _describe(
                    server,
                    reader,
                    writer,
                    require=_ONVIF_BACKCHANNEL,
                )
            )[0] == "RTSP/1.0 200 OK"
            status, headers, _ = await _setup(
                server,
                reader,
                writer,
                track="trackID=0",
                channels="0-1",
                cseq=2,
            )
            assert status == "RTSP/1.0 200 OK"
            session_id = headers["session"].split(";", 1)[0]
            assert (
                await _setup(
                    server,
                    reader,
                    writer,
                    track="trackID=2",
                    channels="4-5",
                    cseq=3,
                    session_id=session_id,
                )
            )[0] == "RTSP/1.0 200 OK"

            await _probe_after_frames(
                server,
                reader,
                writer,
                session_id,
                _interleaved(4, _rtp_packet(b"before-play")),
                cseq=4,
            )
            assert received == []

            assert (await _play(server, reader, writer, session_id, cseq=5))[
                0
            ] == "RTSP/1.0 200 OK"
            await asyncio.wait_for(played.wait(), timeout=1)
            session = play_sessions[0]

            invalid_frames = b"".join(
                (
                    _interleaved(5, _rtp_packet(b"rtcp-channel")),
                    _interleaved(4, _rtp_packet(b"wrong-pt", payload_type=0)),
                    _interleaved(4, b"short"),
                    _interleaved(4, _rtp_packet(b"wrong-version", version=1)),
                    _interleaved(4, b"\x90\x08" + b"\x00" * 10 + b"\xbe\xde\x00\x02"),
                    _interleaved(4, _rtp_packet(b"\x00", padding=1)[:-1] + b"\x00"),
                )
            )
            expected = b"pcma-with-variable-header"
            valid = _rtp_packet(
                expected,
                csrcs=(0x11111111, 0x22222222),
                extension=b"\x01\x02\x03\x04",
                padding=4,
            )
            await _probe_after_frames(
                server,
                reader,
                writer,
                session_id,
                invalid_frames + _interleaved(4, valid),
                cseq=6,
            )
            assert received == [(session, expected)]
        finally:
            writer.close()
            await writer.wait_closed()
            await server.stop()

    asyncio.run(_exercise())


@pytest.mark.parametrize("termination", ["teardown", "eof"])
def test_teardown_callback_runs_once_for_every_backchannel_termination(
    termination: str,
) -> None:
    async def _exercise() -> None:
        server, played, _play_sessions, teardowns = await _start_server()
        reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
        try:
            assert (
                await _describe(
                    server,
                    reader,
                    writer,
                    require=_ONVIF_BACKCHANNEL,
                )
            )[0] == "RTSP/1.0 200 OK"
            status, headers, _ = await _setup(
                server,
                reader,
                writer,
                track="trackID=0",
                channels="0-1",
                cseq=2,
            )
            assert status == "RTSP/1.0 200 OK"
            session_id = headers["session"].split(";", 1)[0]
            assert (
                await _setup(
                    server,
                    reader,
                    writer,
                    track="trackID=2",
                    channels="4-5",
                    cseq=3,
                    session_id=session_id,
                )
            )[0] == "RTSP/1.0 200 OK"
            assert (await _play(server, reader, writer, session_id, cseq=4))[
                0
            ] == "RTSP/1.0 200 OK"
            await asyncio.wait_for(played.wait(), timeout=1)

            if termination == "teardown":
                assert (
                    await _request(
                        writer,
                        reader,
                        f"TEARDOWN {server.url} RTSP/1.0\r\n"
                        "CSeq: 5\r\n"
                        f"Session: {session_id}\r\n\r\n",
                    )
                )[0] == "RTSP/1.0 200 OK"
            else:
                writer.close()
                await writer.wait_closed()

            await asyncio.wait_for(
                _wait_until(lambda: len(teardowns) == 1),
                timeout=1,
            )
            await asyncio.sleep(0)
            assert len(teardowns) == 1
        finally:
            writer.close()
            await writer.wait_closed()
            await server.stop()
            assert len(teardowns) == 1

    asyncio.run(_exercise())

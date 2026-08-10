"""Minimal RTSP server that go2rtc can pull from.

Architecture (one server per camera):

* the camera entity binds an :class:`RtspServer` on a stable, random
  127.0.0.1 port at entity-add and registers
  ``rtsp://127.0.0.1:<port>/`` as the producer URL with HA-bundled
  go2rtc
* go2rtc — when a downstream WebRTC consumer asks for the stream —
  opens a TCP connection to that port and runs the standard RTSP
  pull dance: OPTIONS, DESCRIBE, SETUP (×N), PLAY
* on PLAY we ask the camera entity for an "open session" callback,
  which dials the SIP gateway and starts forwarding RTP packets back
  through the same TCP socket using interleaved framing
  (``$ <ch> <BE16 len> <payload>``)
* TEARDOWN / connection close → we hangup the gateway

Because we're the *server* (and go2rtc is the *client*), there's no
publisher/consumer split or self-loop in go2rtc — the standard
``rtsp://`` source path works as designed.

Default channel allocation (the client can negotiate different values):

* video RTP  → channel 0
* video RTCP → channel 1
* audio RTP  → channel 2
* audio RTCP → channel 3
"""

from __future__ import annotations

import asyncio
import logging
import re
import struct
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Final
from urllib.parse import urlsplit

_LOGGER = logging.getLogger(__name__)

VIDEO_RTP_CHANNEL: Final = 0
VIDEO_RTCP_CHANNEL: Final = 1
AUDIO_RTP_CHANNEL: Final = 2
AUDIO_RTCP_CHANNEL: Final = 3
BACKCHANNEL_RTP_CHANNEL: Final = 4
BACKCHANNEL_RTCP_CHANNEL: Final = 5
ONVIF_BACKCHANNEL_REQUIRE: Final = "www.onvif.org/ver20/backchannel"

_USER_AGENT = "ABB-Welcome-HA-RTSP-Server/1.0"

# If the downstream consumer (HA-bundled go2rtc, then ffmpeg) stalls, the
# asyncio transport's write buffer would otherwise grow without bound and
# exhaust memory — we never drain on the RTP hot path on purpose, to avoid
# adding latency.  Past this many buffered bytes we drop packets instead: for
# a live doorbell stream a dropped packet is recoverable, an OOM is not.  On
# the normal localhost loopback the buffer sits near zero, so this never fires.
_MAX_WRITE_BUFFER_BYTES = 4 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class _InterleavedFrame:
    """One RTP/RTCP frame received on the RTSP TCP connection."""

    channel: int
    payload: bytes


@dataclass
class RtspSession:
    """Per-client state passed back to the camera entity."""

    session_id: str
    writer: asyncio.StreamWriter
    write_lock: asyncio.Lock
    video_channels: tuple[int, int] | None = None
    audio_channels: tuple[int, int] | None = None
    backchannel_channels: tuple[int, int] | None = None
    backchannel_negotiated: bool = False
    playing: bool = False
    overflow_drops: int = 0

    @property
    def has_video(self) -> bool:
        """Return whether SETUP negotiated the video track."""
        return self.video_channels is not None

    @property
    def has_audio(self) -> bool:
        """Return whether SETUP negotiated the audio track."""
        return self.audio_channels is not None

    @property
    def has_backchannel(self) -> bool:
        """Return whether SETUP negotiated the client-to-server audio track."""
        return self.backchannel_channels is not None

    def bind_track(self, track: str, channels: tuple[int, int]) -> bool:
        """Bind one media track to a validated RTP/RTCP channel pair."""
        if (
            track not in {"video", "audio", "backchannel"}
            or channels[0] == channels[1]
            or any(channel < 0 or channel > 0xFF for channel in channels)
        ):
            return False
        current = {
            "video": self.video_channels,
            "audio": self.audio_channels,
            "backchannel": self.backchannel_channels,
        }[track]
        if current is not None:
            return current == channels
        for other in (
            self.video_channels,
            self.audio_channels,
            self.backchannel_channels,
        ):
            if other is not None and set(channels) & set(other):
                return False
        if track == "video":
            self.video_channels = channels
        elif track == "audio":
            self.audio_channels = channels
        else:
            self.backchannel_channels = channels
        return True

    def push_video_rtp(self, rtp_data: bytes) -> bool:
        """Send video RTP on the negotiated video channel."""
        if self.video_channels is None:
            return True
        return self.push_rtp(self.video_channels[0], rtp_data)

    def push_audio_rtp(self, rtp_data: bytes) -> bool:
        """Send audio RTP on the negotiated audio channel."""
        if self.audio_channels is None:
            return True
        return self.push_rtp(self.audio_channels[0], rtp_data)

    def push_video_rtcp(self, rtcp_data: bytes) -> bool:
        """Send video RTCP on the negotiated video RTCP channel."""
        if self.video_channels is None:
            return True
        return self.push_rtp(self.video_channels[1], rtcp_data)

    def push_audio_rtcp(self, rtcp_data: bytes) -> bool:
        """Send audio RTCP on the negotiated audio RTCP channel."""
        if self.audio_channels is None:
            return True
        return self.push_rtp(self.audio_channels[1], rtcp_data)

    def close(self) -> None:
        """Close this RTSP client connection."""
        try:
            self.writer.close()
        except Exception:  # noqa: BLE001
            pass

    def push_rtp(self, channel: int, rtp_data: bytes) -> bool:
        """Frame + send one RTP packet on the established TCP connection."""
        if self.writer.is_closing():
            return False
        if len(rtp_data) > 0xFFFF:
            return False
        transport = self.writer.transport
        if transport is not None:
            try:
                buffered = transport.get_write_buffer_size()
            except Exception:  # noqa: BLE001
                buffered = 0
            if buffered > _MAX_WRITE_BUFFER_BYTES:
                # Keep the session alive (it can catch up) but shed this packet
                # so a stalled consumer can't grow the buffer unbounded.
                self.overflow_drops += 1
                if self.overflow_drops % 200 == 1:
                    _LOGGER.warning(
                        "[abb-rtsp] session %s consumer stalled (%d bytes "
                        "buffered); dropping RTP (total dropped=%d)",
                        self.session_id, buffered, self.overflow_drops,
                    )
                return True
        header = struct.pack("!cBH", b"$", channel, len(rtp_data))
        try:
            self.writer.write(header + rtp_data)
        except (BrokenPipeError, ConnectionResetError, OSError) as err:
            _LOGGER.debug("[abb-rtsp] interleaved write failed: %s", err)
            return False
        return True


class RtspServer:
    """One per-camera RTSP server (TCP, control + interleaved RTP)."""

    def __init__(
        self,
        *,
        host: str,
        on_describe: Callable[[], Awaitable[str | None]],
        on_play: Callable[[RtspSession], Awaitable[None]],
        on_teardown: Callable[[RtspSession], Awaitable[None]],
        on_backchannel: Callable[[RtspSession, bytes], None] | None = None,
    ) -> None:
        self._host = host
        self._on_describe = on_describe
        self._on_play = on_play
        self._on_teardown = on_teardown
        self._on_backchannel = on_backchannel
        self._server: asyncio.base_events.Server | None = None
        self._port: int = 0
        self._next_session = 1
        self._sessions: dict[str, RtspSession] = {}

    @property
    def port(self) -> int:
        return self._port

    @property
    def url(self) -> str:
        return f"rtsp://{self._host}:{self._port}/"

    @property
    def session_count(self) -> int:
        return len(self._sessions)

    async def start(self) -> None:
        self._server = await asyncio.start_server(
            self._handle_connection, self._host, 0
        )
        self._port = self._server.sockets[0].getsockname()[1]
        _LOGGER.info("[abb-rtsp] listening on %s", self.url)

    async def stop(self) -> None:
        for sess in list(self._sessions.values()):
            try:
                sess.writer.close()
            except Exception:  # noqa: BLE001
                pass
        self._sessions.clear()
        if self._server is not None:
            self._server.close()
            try:
                await self._server.wait_closed()
            except Exception:  # noqa: BLE001
                pass
            self._server = None

    # ------------------------------------------------------------------ #

    async def _handle_connection(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        peer = writer.get_extra_info("peername")
        _LOGGER.info("[abb-rtsp] %s connected", peer)
        write_lock = asyncio.Lock()
        session_id: str | None = None
        play_task: asyncio.Task[None] | None = None
        backchannel_negotiated = False
        try:
            while True:
                item = await self._read_request(reader)
                if item is None:
                    break
                if isinstance(item, _InterleavedFrame):
                    if session_id is not None:
                        sess = self._sessions.get(session_id)
                        if sess is not None:
                            self._handle_backchannel_frame(sess, item)
                    continue
                method, url, headers, body = item
                cseq = headers.get("cseq", "0")
                _LOGGER.debug(
                    "[abb-rtsp] %s %s %s (CSeq=%s)",
                    peer, method, url, cseq,
                )

                required_options = self._required_options(headers)
                unsupported_options = [
                    option
                    for option in required_options
                    if option != ONVIF_BACKCHANNEL_REQUIRE
                    or self._on_backchannel is None
                ]
                if unsupported_options:
                    await self._send_response(
                        writer,
                        write_lock,
                        551,
                        "Option Not Supported",
                        {
                            "CSeq": cseq,
                            "Unsupported": ", ".join(unsupported_options),
                        },
                    )
                    continue
                requires_backchannel = (
                    ONVIF_BACKCHANNEL_REQUIRE in required_options
                )
                if (
                    method != "DESCRIBE"
                    and requires_backchannel
                    and not backchannel_negotiated
                ):
                    await self._send_response(
                        writer,
                        write_lock,
                        455,
                        "Method Not Valid in This State",
                        {"CSeq": cseq},
                    )
                    continue

                if method == "OPTIONS":
                    await self._send_response(
                        writer, write_lock, 200, "OK",
                        {"CSeq": cseq, "Public": "OPTIONS, DESCRIBE, SETUP, PLAY, TEARDOWN, GET_PARAMETER"},
                    )
                    continue

                if method == "DESCRIBE":
                    sdp = await self._on_describe()
                    if sdp is None:
                        await self._send_response(
                            writer, write_lock, 503, "Service Unavailable",
                            {"CSeq": cseq},
                        )
                        continue
                    if requires_backchannel:
                        sdp = self._with_onvif_backchannel(sdp)
                        if sdp is None:
                            await self._send_response(
                                writer,
                                write_lock,
                                500,
                                "Internal Server Error",
                                {"CSeq": cseq},
                            )
                            continue
                    base = url if url.endswith("/") else url + "/"
                    _LOGGER.info(
                        "[abb-rtsp] DESCRIBE response (CSeq=%s, base=%s):\n%s",
                        cseq, base, sdp.replace("\r\n", "\n"),
                    )
                    await self._send_response(
                        writer, write_lock, 200, "OK",
                        {
                            "CSeq": cseq,
                            "Content-Type": "application/sdp",
                            "Content-Base": base,
                        },
                        body=sdp.encode("utf-8"),
                    )
                    if requires_backchannel:
                        backchannel_negotiated = True
                        if session_id is not None:
                            sess = self._sessions.get(session_id)
                            if sess is not None:
                                sess.backchannel_negotiated = True
                    continue

                if method == "SETUP":
                    request_session_id = self._request_session_id(headers)
                    if (
                        (session_id is None and request_session_id is not None)
                        or (
                            session_id is not None
                            and request_session_id != session_id
                        )
                    ):
                        await self._send_response(
                            writer,
                            write_lock,
                            454,
                            "Session Not Found",
                            {"CSeq": cseq},
                        )
                        continue
                    transport = headers.get("transport", "")
                    if not self._is_tcp_interleaved_transport(transport):
                        # We only support TCP-interleaved transport.
                        await self._send_response(
                            writer, write_lock, 461, "Unsupported Transport",
                            {"CSeq": cseq},
                        )
                        continue
                    sess = (
                        self._sessions[session_id]
                        if session_id is not None
                        else RtspSession(
                            session_id="",
                            writer=writer,
                            write_lock=write_lock,
                            backchannel_negotiated=backchannel_negotiated,
                        )
                    )
                    if (
                        self._on_backchannel is not None
                        and self._is_backchannel_url(url)
                        and not backchannel_negotiated
                    ):
                        await self._send_response(
                            writer,
                            write_lock,
                            455,
                            "Method Not Valid in This State",
                            {"CSeq": cseq},
                        )
                        continue
                    track = self._track_from_url(
                        url,
                        sess,
                        allow_backchannel=backchannel_negotiated,
                    )
                    if track is None:
                        await self._send_response(
                            writer,
                            write_lock,
                            459,
                            "Aggregate Operation Not Allowed",
                            {"CSeq": cseq},
                        )
                        continue
                    interleaved = self._parse_interleaved(transport)
                    if self._has_interleaved_parameter(transport) and interleaved is None:
                        await self._send_response(
                            writer,
                            write_lock,
                            461,
                            "Unsupported Transport",
                            {"CSeq": cseq},
                        )
                        continue
                    if interleaved is None:
                        interleaved = self._default_channels(track, sess)
                    if not sess.bind_track(track, interleaved):
                        await self._send_response(
                            writer,
                            write_lock,
                            461,
                            "Unsupported Transport",
                            {"CSeq": cseq},
                        )
                        continue
                    # Do not publish a session until both the control URL and
                    # transport have been validated and the track is bound.
                    # Otherwise a malformed first SETUP followed by PLAY can
                    # open the upstream intercom without any usable media.
                    if session_id is None:
                        session_id = f"{self._next_session:08x}"
                        self._next_session += 1
                        sess.session_id = session_id
                        self._sessions[session_id] = sess
                    transport_resp = transport.split(";", 1)[0] + ";unicast;" + (
                        f"interleaved={interleaved[0]}-{interleaved[1]}"
                    )
                    await self._send_response(
                        writer, write_lock, 200, "OK",
                        {
                            "CSeq": cseq,
                            "Transport": transport_resp,
                            "Session": f"{session_id};timeout=60",
                        },
                    )
                    _LOGGER.info(
                        "[abb-rtsp] SETUP peer=%s session=%s cseq=%s "
                        "track=%s interleaved=%s has_video=%s has_audio=%s",
                        peer, session_id, cseq, track, interleaved,
                        sess.has_video, sess.has_audio,
                    )
                    continue

                if method == "PLAY":
                    if (
                        session_id is None
                        or session_id not in self._sessions
                        or self._request_session_id(headers) != session_id
                    ):
                        await self._send_response(
                            writer, write_lock, 454, "Session Not Found",
                            {"CSeq": cseq},
                        )
                        continue
                    sess = self._sessions[session_id]
                    if not (sess.has_video or sess.has_audio):
                        await self._send_response(
                            writer,
                            write_lock,
                            455,
                            "Method Not Valid in This State",
                            {"CSeq": cseq, "Session": session_id},
                        )
                        continue
                    already_playing = sess.playing
                    sess.playing = True
                    await self._send_response(
                        writer, write_lock, 200, "OK",
                        {"CSeq": cseq, "Session": session_id},
                    )
                    _LOGGER.info(
                        "[abb-rtsp] PLAY peer=%s session=%s cseq=%s "
                        "has_video=%s has_audio=%s",
                        peer, session_id, cseq, sess.has_video, sess.has_audio,
                    )
                    if not already_playing:
                        # Dial/accept can take seconds.  Keep the RTSP control
                        # loop responsive so EOF or TEARDOWN can cancel a
                        # pending upstream call before it opens late.
                        play_task = asyncio.create_task(
                            self._run_on_play(sess),
                            name=f"abb-rtsp-play-{session_id}",
                        )
                    continue

                if method == "TEARDOWN":
                    if (
                        session_id is None
                        or session_id not in self._sessions
                        or self._request_session_id(headers) != session_id
                    ):
                        await self._send_response(
                            writer,
                            write_lock,
                            454,
                            "Session Not Found",
                            {"CSeq": cseq},
                        )
                        continue
                    _LOGGER.info(
                        "[abb-rtsp] TEARDOWN peer=%s session=%s cseq=%s",
                        peer, session_id or "", cseq,
                    )
                    await self._send_response(
                        writer, write_lock, 200, "OK",
                        {"CSeq": cseq, "Session": session_id or ""},
                    )
                    break

                if method == "GET_PARAMETER":
                    if (
                        session_id is not None
                        and self._request_session_id(headers) != session_id
                    ):
                        await self._send_response(
                            writer,
                            write_lock,
                            454,
                            "Session Not Found",
                            {"CSeq": cseq},
                        )
                        continue
                    response_headers = {"CSeq": cseq}
                    if session_id is not None:
                        response_headers["Session"] = session_id
                    await self._send_response(
                        writer,
                        write_lock,
                        200,
                        "OK",
                        response_headers,
                    )
                    continue

                await self._send_response(
                    writer, write_lock, 501, "Not Implemented",
                    {"CSeq": cseq},
                )
        except (asyncio.IncompleteReadError, ConnectionResetError, ConnectionAbortedError):
            pass
        except Exception as err:  # noqa: BLE001
            _LOGGER.exception("[abb-rtsp] connection error: %s", err)
        finally:
            if play_task is not None:
                if not play_task.done():
                    play_task.cancel()
                try:
                    await play_task
                except asyncio.CancelledError:
                    pass
            sess = self._sessions.pop(session_id, None) if session_id else None
            if sess is not None:
                try:
                    await self._on_teardown(sess)
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("[abb-rtsp] on_teardown raised: %s", err)
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass
            _LOGGER.info("[abb-rtsp] %s disconnected", peer)

    async def _run_on_play(self, sess: RtspSession) -> None:
        """Run the upstream media attach without blocking RTSP control."""
        try:
            await self._on_play(sess)
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001
            _LOGGER.exception("[abb-rtsp] on_play raised: %s", err)

    @staticmethod
    def _is_tcp_interleaved_transport(transport: str) -> bool:
        """Accept one exact RTP-over-RTSP/TCP transport alternative."""
        alternatives = [part.strip() for part in transport.split(",") if part.strip()]
        if len(alternatives) != 1:
            return False
        protocol = alternatives[0].split(";", 1)[0].strip().upper()
        return protocol == "RTP/AVP/TCP"

    @staticmethod
    def _request_session_id(headers: dict[str, str]) -> str | None:
        """Return the exact RTSP session token, or ``None`` when absent."""
        if "session" not in headers:
            return None
        return headers["session"].split(";", 1)[0].strip()

    @staticmethod
    def _required_options(headers: dict[str, str]) -> tuple[str, ...]:
        """Parse exact RTSP Require option tags, preserving their order."""
        raw = headers.get("require", "")
        return tuple(option.strip() for option in raw.split(",") if option.strip())

    @staticmethod
    def _with_onvif_backchannel(sdp: str) -> str | None:
        """Advertise ONVIF receive tracks plus one PCMA send track."""
        normalized = sdp.replace("\r\n", "\n").replace("\r", "\n")
        lines = normalized.split("\n")
        while lines and not lines[-1]:
            lines.pop()
        if not any(line.startswith("m=") for line in lines):
            return None
        if any(line.lower() == "a=control:trackid=2" for line in lines):
            return None

        augmented: list[str] = []
        in_media = False
        has_direction = False
        for line in lines:
            if line.startswith("m="):
                if in_media and not has_direction:
                    augmented.append("a=recvonly")
                in_media = True
                has_direction = False
            elif in_media and line.lower() in {
                "a=sendrecv",
                "a=sendonly",
                "a=recvonly",
                "a=inactive",
            }:
                # The integration owns the base SDP and all existing tracks
                # flow server-to-client. Replace any stale direction rather
                # than advertising an ambiguous ONVIF contract.
                continue
            augmented.append(line)
        if in_media:
            augmented.append("a=recvonly")
        augmented.extend(
            [
                "m=audio 0 RTP/AVP 8",
                "a=rtpmap:8 PCMA/8000",
                "a=control:trackID=2",
                "a=sendonly",
                "",
            ]
        )
        return "\r\n".join(augmented) + "\r\n"

    @staticmethod
    def _is_backchannel_url(url: str) -> bool:
        """Return whether an explicit control URL targets trackID 2."""
        lowered = url.lower()
        matches = re.findall(
            r"(?:^|[/;?&])trackid=(\d+)(?:$|[/;?&])",
            url,
            flags=re.IGNORECASE,
        )
        return (
            len(matches) == 1
            and lowered.count("trackid") == 1
            and matches[0] == "2"
        )

    def _handle_backchannel_frame(
        self,
        sess: RtspSession,
        frame: _InterleavedFrame,
    ) -> None:
        """Validate and publish one negotiated PCMA RTP frame."""
        channels = sess.backchannel_channels
        if (
            self._on_backchannel is None
            or not sess.backchannel_negotiated
            or not sess.playing
            or channels is None
            or frame.channel != channels[0]
        ):
            return
        payload = self._pcma_rtp_payload(frame.payload)
        if payload is None:
            return
        try:
            self._on_backchannel(sess, payload)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug(
                "[abb-rtsp] backchannel frame rejected session=%s: %s",
                sess.session_id,
                err,
            )

    @staticmethod
    def _pcma_rtp_payload(packet: bytes) -> bytes | None:
        """Extract PT8 PCMA from variable-header RTP, fail closed."""
        if len(packet) < 12 or packet[0] >> 6 != 2:
            return None
        if packet[1] & 0x7F != 8:
            return None
        offset = 12 + ((packet[0] & 0x0F) * 4)
        if len(packet) < offset:
            return None
        if packet[0] & 0x10:
            if len(packet) < offset + 4:
                return None
            words = struct.unpack_from("!H", packet, offset + 2)[0]
            offset += 4 + (words * 4)
            if len(packet) < offset:
                return None
        end = len(packet)
        if packet[0] & 0x20:
            padding = packet[-1]
            if padding == 0 or padding > end - offset:
                return None
            end -= padding
        return packet[offset:end] or None

    @staticmethod
    def _has_interleaved_parameter(transport: str) -> bool:
        """Return whether Transport explicitly declares interleaved channels."""
        return any(
            part.partition("=")[0].strip().lower() == "interleaved"
            for part in transport.split(";")[1:]
        )

    @staticmethod
    def _parse_interleaved(transport: str) -> tuple[int, int] | None:
        values = [
            value.strip()
            for part in transport.split(";")[1:]
            for key, separator, value in [part.partition("=")]
            if separator and key.strip().lower() == "interleaved"
        ]
        if len(values) != 1:
            return None
        match = re.fullmatch(r"(\d+)\s*-\s*(\d+)", values[0])
        if match is None:
            return None
        return int(match.group(1)), int(match.group(2))

    @staticmethod
    def _track_from_url(
        url: str,
        sess: RtspSession,
        *,
        allow_backchannel: bool = False,
    ) -> str | None:
        """Resolve the SDP media track, with a safe SETUP-order fallback."""
        lowered = url.lower()
        matches = re.findall(
            r"(?:^|[/;?&])trackid=(\d+)(?:$|[/;?&])",
            url,
            flags=re.IGNORECASE,
        )
        if "trackid" in lowered:
            # Any explicit but malformed, duplicated, or unsupported control
            # token is terminal. It must never fall through to SETUP-order
            # inference (for example trackID=999x becoming the video track).
            if len(matches) != 1 or lowered.count("trackid") != 1:
                return None
            track_id = int(matches[0])
            if track_id == 0:
                return "video"
            if track_id == 1:
                return "audio"
            if track_id == 2 and allow_backchannel:
                return "backchannel"
            return None
        path = urlsplit(url).path.rstrip("/")
        control_name = path.rsplit("/", 1)[-1].lower() if path else ""
        if control_name == "video":
            return "video"
        if control_name == "audio":
            return "audio"
        if control_name:
            return None
        if not sess.has_video:
            return "video"
        if not sess.has_audio:
            return "audio"
        return None

    @staticmethod
    def _default_channels(track: str, sess: RtspSession) -> tuple[int, int]:
        """Choose non-conflicting channels when SETUP omits interleaved."""
        preferred = {
            "video": (VIDEO_RTP_CHANNEL, VIDEO_RTCP_CHANNEL),
            "audio": (AUDIO_RTP_CHANNEL, AUDIO_RTCP_CHANNEL),
            "backchannel": (
                BACKCHANNEL_RTP_CHANNEL,
                BACKCHANNEL_RTCP_CHANNEL,
            ),
        }[track]
        occupied = set()
        for channels in (
            sess.video_channels,
            sess.audio_channels,
            sess.backchannel_channels,
        ):
            if channels is not None:
                occupied.update(channels)
        if not set(preferred) & occupied:
            return preferred
        for rtp_channel in range(0, 0xFF, 2):
            candidate = (rtp_channel, rtp_channel + 1)
            if not set(candidate) & occupied:
                return candidate
        raise RuntimeError("no RTSP interleaved channel pair available")

    @staticmethod
    async def _read_request(
        reader: asyncio.StreamReader,
    ) -> tuple[str, str, dict[str, str], bytes] | _InterleavedFrame | None:
        head = bytearray()
        first = await reader.read(1)
        if not first:
            return None
        if first == b"$":
            channel_and_length = await reader.readexactly(3)
            channel, length = struct.unpack("!BH", channel_and_length)
            return _InterleavedFrame(
                channel=channel,
                payload=await reader.readexactly(length),
            )
        head.extend(first)
        while True:
            line = await reader.readline()
            if not line:
                raise asyncio.IncompleteReadError(bytes(head), None)
            head.extend(line)
            if line in (b"\r\n", b"\n"):
                break
        text = head.decode("utf-8", errors="replace")
        lines = text.split("\r\n")
        request_line = lines[0]
        parts = request_line.split(" ", 2)
        if len(parts) < 3:
            return None
        method, url = parts[0].upper(), parts[1]
        headers: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                key = k.strip().lower()
                value = v.strip()
                if key in headers:
                    headers[key] = f"{headers[key]}, {value}"
                else:
                    headers[key] = value
        cl = int(headers.get("content-length", "0"))
        body = await reader.readexactly(cl) if cl else b""
        return method, url, headers, body

    @staticmethod
    async def _send_response(
        writer: asyncio.StreamWriter,
        lock: asyncio.Lock,
        code: int,
        reason: str,
        headers: dict[str, str],
        body: bytes = b"",
    ) -> None:
        lines = [f"RTSP/1.0 {code} {reason}"]
        for k, v in headers.items():
            lines.append(f"{k}: {v}")
        lines.append(f"Server: {_USER_AGENT}")
        if body:
            lines.append(f"Content-Length: {len(body)}")
        lines.append("")
        lines.append("")
        payload = "\r\n".join(lines).encode("utf-8") + body
        async with lock:
            try:
                writer.write(payload)
                await writer.drain()
            except (BrokenPipeError, ConnectionResetError, OSError) as err:
                _LOGGER.debug("[abb-rtsp] response send failed: %s", err)
                raise

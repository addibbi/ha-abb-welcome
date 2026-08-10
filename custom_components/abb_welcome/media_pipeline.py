"""On-demand RTP receiver + RTSP publisher for ABB streaming.

The integration's job:

* SIP-dial the outdoor station when a downstream WebRTC consumer asks
  for the stream
* receive the gateway's RTP/AVP (H.264 video + PCMA audio) on UDP
* push each packet onto an RTSP control connection to HA's bundled
  go2rtc — TCP-interleaved, so video/audio framing is preserved and
  there's no extra muxing latency or "green frame" recovery problem

Closing the pipeline tears everything down: cancel keepalives, BYE
the SIP call, TEARDOWN the RTSP session.
"""

from __future__ import annotations

import asyncio
import base64
import ipaddress
import logging
import math
import secrets
import socket
import struct
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from .gateway_profile import MediaProfile
from .intercom_dialer import (
    CallState,
    Door,
    IntercomDialer,
    MediaDescription,
    ParsedSdp,
)
from .media_crypto import MediaCryptoError, parse_session_crypto

_LOGGER = logging.getLogger(__name__)

_KEEPALIVE_INTERVAL = 1.0
_RTCP_INTERVAL = 5.0
_KEYFRAME_REQUEST_INTERVAL = 0.5
_MAX_KEYFRAME_REQUESTS = 20
_PCMA_SILENCE_20MS = b"\xd5" * 160
_SUPPORTED_RTP_PROTOCOLS = frozenset({"RTP/AVP", "RTP/AVPF"})


def _build_rtp_keepalive(seq: int, pt: int = 0) -> bytes:
    return struct.pack("!BBHII", 0x80, pt & 0x7F, seq & 0xFFFF, 0, 0xCAFEBABE)


def _build_rtcp_pli(reporter: int, media: int) -> bytes:
    return struct.pack("!BBHII", 0x81, 206, 2, reporter, media)


def _build_rtcp_fir(reporter: int, media: int, sequence: int) -> bytes:
    """Build a PSFB Full Intra Request packet (RFC 5104 section 4.3.1)."""
    return struct.pack(
        "!BBHIIIBBBB",
        0x84,
        206,
        4,
        reporter & 0xFFFFFFFF,
        0,
        media & 0xFFFFFFFF,
        sequence & 0xFF,
        0,
        0,
        0,
    )


def _build_rtcp_rr(reporter: int, source: int, last_seq: int) -> bytes:
    return struct.pack(
        "!BBH IIIIIII",
        0x81, 201, 7,
        reporter & 0xFFFFFFFF,
        source & 0xFFFFFFFF,
        0,
        last_seq & 0xFFFFFFFF,
        0, 0, 0,
    )


def _rtp_payload_bounds(data: bytes) -> tuple[int, int] | None:
    if len(data) < 12 or (data[0] >> 6) != 2:
        return None
    cc = data[0] & 0x0F
    offset = 12 + (cc * 4)
    if len(data) < offset:
        return None
    if data[0] & 0x10:
        if len(data) < offset + 4:
            return None
        extension_words = struct.unpack_from("!H", data, offset + 2)[0]
        offset += 4 + (extension_words * 4)
        if len(data) < offset:
            return None
    end = len(data)
    if data[0] & 0x20:
        padding = data[-1]
        if padding == 0 or padding > end - offset:
            return None
        end -= padding
    return offset, end


def _rtp_payload(data: bytes) -> bytes | None:
    bounds = _rtp_payload_bounds(data)
    if bounds is None:
        return None
    return data[bounds[0]:bounds[1]]


def _decrypt_abb_payload(payload: bytes, key: bytes) -> bytes | None:
    """Decrypt ABB's u16/AES-ECB payload envelope."""
    if len(payload) < 18:
        return None
    clear_length = int.from_bytes(payload[:2], "big")
    ciphertext = payload[2:]
    if (
        clear_length <= 0
        or len(ciphertext) % 16 != 0
        or clear_length > len(ciphertext)
        or len(ciphertext) - clear_length > 15
    ):
        return None
    decryptor = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
    padded_clear = decryptor.update(ciphertext) + decryptor.finalize()
    if any(padded_clear[clear_length:]):
        return None
    return padded_clear[:clear_length]


def _encrypt_abb_payload(clear: bytes, key: bytes) -> bytes:
    """Wrap one clear payload in ABB's u16/AES-ECB envelope."""
    if not clear or len(clear) > 0xFFFF:
        raise ValueError("ABB AES payload must contain 1..65535 clear bytes")
    padded_length = (len(clear) + 15) & ~15
    padded_clear = clear + (b"\x00" * (padded_length - len(clear)))
    encryptor = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    ciphertext = encryptor.update(padded_clear) + encryptor.finalize()
    return len(clear).to_bytes(2, "big") + ciphertext


def _decrypt_abb_rtp(data: bytes, key: bytes) -> bytes | None:
    """Remove the ABB AES wrapper while preserving the RTP header."""
    bounds = _rtp_payload_bounds(data)
    if bounds is None:
        return None
    start, end = bounds
    clear = _decrypt_abb_payload(data[start:end], key)
    if clear is None:
        return None
    # RTP-level padding, if present, belonged to the encrypted datagram and
    # has already been excluded by ``bounds``.  The clear packet needs none.
    header = bytes((data[0] & ~0x20,)) + data[1:start]
    return header + clear


def _decrypt_abb_video_rtp(data: bytes, key: bytes) -> bytes | None:
    """Remove the ABB u16/AES-ECB wrapper from one video RTP payload."""
    clear_packet = _decrypt_abb_rtp(data, key)
    if clear_packet is None:
        return None
    clear = _rtp_payload(clear_packet)
    if not clear:
        return None
    nal_type = clear[0] & 0x1F
    if clear[0] & 0x80 or nal_type == 0 or nal_type >= 30:
        return None
    return clear_packet


def _decrypt_abb_audio_rtp(
    data: bytes,
    key: bytes,
    *,
    expected_samples: int | None = None,
) -> bytes | None:
    """Remove the ABB u16/AES-ECB wrapper from one audio RTP payload."""
    clear_packet = _decrypt_abb_rtp(data, key)
    if clear_packet is None:
        return None
    payload = _rtp_payload(clear_packet)
    if payload is None or (
        expected_samples is not None and len(payload) != expected_samples
    ):
        return None
    return clear_packet


def _linear16_to_pcma_sample(sample: int) -> int:
    sample = max(-32768, min(32767, sample)) >> 3
    if sample >= 0:
        mask = 0xD5
    else:
        mask = 0x55
        sample = -sample - 1
    if sample > 0xFFF:
        sample = 0xFFF

    seg_ends = (0x1F, 0x3F, 0x7F, 0xFF, 0x1FF, 0x3FF, 0x7FF, 0xFFF)
    seg = 0
    while seg < 8 and sample > seg_ends[seg]:
        seg += 1

    if seg >= 8:
        aval = 0x7F
    else:
        aval = seg << 4
        if seg < 2:
            aval |= (sample >> 1) & 0x0F
        else:
            aval |= (sample >> seg) & 0x0F
    return aval ^ mask


try:  # numpy ships with Home Assistant core; degrade gracefully if absent.
    import numpy as _np
except Exception:  # noqa: BLE001 - any import failure means "no fast path"
    _np = None

# A-law has only 65 536 possible 16-bit inputs, so we precompute the whole
# mapping once from the reference scalar encoder.  The table is therefore
# byte-for-byte identical to the per-sample implementation, but lookups are
# branch-free.  Talkback encoding runs inside the event loop on every audio
# chunk, so keeping it off the per-sample Python path keeps RTP forwarding for
# the rest of the pipeline responsive.
_ALAW_TABLE: bytes = bytes(_linear16_to_pcma_sample(s) for s in range(-32768, 32768))
_ALAW_LUT = _np.frombuffer(_ALAW_TABLE, dtype=_np.uint8) if _np is not None else None


def _encode_pcm16le_to_pcma(pcm: bytes) -> bytes:
    n = len(pcm) // 2
    if n == 0:
        return b""
    usable = pcm[: n * 2]
    if _ALAW_LUT is not None:
        # int16 + 32768 would overflow the int16 dtype, so widen first.
        samples = _np.frombuffer(usable, dtype="<i2").astype(_np.int32)
        return _ALAW_LUT[samples + 32768].tobytes()
    table = _ALAW_TABLE
    out = bytearray(n)
    for i, sample in enumerate(struct.unpack("<%dh" % n, usable)):
        out[i] = table[sample + 32768]
    return bytes(out)


class _PCMATalkSender:
    """PCMA RTP sender that stays silent until talkback is requested."""

    def __init__(
        self,
        transport: asyncio.DatagramTransport,
        dest: tuple[str, int],
        *,
        payload_type: int = 8,
        samples_per_packet: int = 160,
        packet_rate: int = 50,
        max_queue_frames: int = 25,
        encrypt_key: bytes | None = None,
    ) -> None:
        self.transport = transport
        self.dest = dest
        self.payload_type = payload_type
        self.samples_per_packet = samples_per_packet
        self.interval = 1.0 / packet_rate
        self.max_queue_frames = max_queue_frames
        self._encrypt_key = encrypt_key
        self._silence_payload = b"\xd5" * samples_per_packet
        self.ssrc = secrets.randbits(32)
        self.seq = secrets.randbits(16)
        self.timestamp = secrets.randbits(32)
        self.talking = False
        self._marker_next = False
        self._pcm_buffer = bytearray()
        self._pcma_buffer = bytearray()
        self._queued_pcma: deque[bytes] = deque()
        self._task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()
        self._pcm_ready = asyncio.Event()
        self._talk_generation = 0
        self.packets_sent = 0
        self.bytes_sent = 0
        self.frames_received = 0
        self.voice_packets_sent = 0
        self.silence_packets_sent = 0
        self.underrun_silence_packets = 0
        self.dropped_frames = 0

    @property
    def active(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self) -> None:
        if self._task is not None:
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._loop(), name="abb_pcma_talk_sender")

    async def stop(self) -> None:
        self.stop_talk()
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._task = None

    def start_talk(self) -> None:
        self._talk_generation += 1
        self.talking = True
        self._marker_next = True

    def stop_talk(self) -> None:
        self._talk_generation += 1
        self.talking = False
        self._marker_next = False
        self._pcm_ready.clear()
        self._pcm_buffer.clear()
        self._pcma_buffer.clear()
        self._queued_pcma.clear()

    async def drain(self, timeout: float = 1.0) -> None:
        deadline = asyncio.get_running_loop().time() + timeout
        while self._queued_pcma and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(self.interval)

    def feed_pcm16le(self, pcm: bytes) -> int:
        if not self.talking:
            return 0
        self._pcm_buffer.extend(pcm)
        frame_bytes = self.samples_per_packet * 2
        queued = 0
        while len(self._pcm_buffer) >= frame_bytes:
            frame = bytes(self._pcm_buffer[:frame_bytes])
            del self._pcm_buffer[:frame_bytes]
            self._queued_pcma.append(_encode_pcm16le_to_pcma(frame))
            self.frames_received += 1
            queued += 1
            while len(self._queued_pcma) > self.max_queue_frames:
                self._queued_pcma.popleft()
                self.dropped_frames += 1
        if queued:
            # Starting talkback alone must never emit RTP. Wake the sender only
            # after the owner supplied at least one complete PCM frame.
            self._pcm_ready.set()
        return queued

    def feed_pcma(self, pcma: bytes) -> int:
        """Queue already encoded G.711 A-law samples from an RTSP backchannel."""
        if not self.talking:
            return 0
        self._pcma_buffer.extend(pcma)
        frame_bytes = self.samples_per_packet
        queued = 0
        while len(self._pcma_buffer) >= frame_bytes:
            frame = bytes(self._pcma_buffer[:frame_bytes])
            del self._pcma_buffer[:frame_bytes]
            self._queued_pcma.append(frame)
            self.frames_received += 1
            queued += 1
            while len(self._queued_pcma) > self.max_queue_frames:
                self._queued_pcma.popleft()
                self.dropped_frames += 1
        if queued:
            self._pcm_ready.set()
        return queued

    async def _loop(self) -> None:
        loop = asyncio.get_running_loop()
        next_at = loop.time()
        while not self._stop.is_set():
            if not self.talking or not self._pcm_ready.is_set():
                await self._pcm_ready.wait()
                next_at = loop.time()
                continue

            generation = self._talk_generation
            payload = self._silence_payload
            marker = False
            if self._queued_pcma:
                payload = self._queued_pcma.popleft()
                marker = self._marker_next
                self._marker_next = False
                self.voice_packets_sent += 1
            else:
                self.underrun_silence_packets += 1
                self.silence_packets_sent += 1

            if self.talking and generation == self._talk_generation:
                self._send_pcma(payload, marker=marker)
            next_at += self.interval
            sleep_for = next_at - loop.time()
            if sleep_for > 0:
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=sleep_for)
                    return
                except asyncio.TimeoutError:
                    pass
            else:
                next_at = loop.time()

    def _send_pcma(self, payload: bytes, *, marker: bool = False) -> None:
        header = struct.pack(
            "!BBHII",
            0x80,
            (0x80 if marker else 0) | (self.payload_type & 0x7F),
            self.seq & 0xFFFF,
            self.timestamp & 0xFFFFFFFF,
            self.ssrc & 0xFFFFFFFF,
        )
        wire_payload = (
            _encrypt_abb_payload(payload, self._encrypt_key)
            if self._encrypt_key is not None
            else payload
        )
        self.transport.sendto(header + wire_payload, self.dest)
        self.packets_sent += 1
        self.bytes_sent += len(header) + len(wire_payload)
        self.seq = (self.seq + 1) & 0xFFFF
        self.timestamp = (self.timestamp + len(payload)) & 0xFFFFFFFF

    def stats(self) -> dict[str, Any]:
        return {
            "talking": self.talking,
            "active": self.active,
            "packets": self.packets_sent,
            "bytes": self.bytes_sent,
            "frames": self.frames_received,
            "voice_packets": self.voice_packets_sent,
            "silence_packets": self.silence_packets_sent,
            "underrun_packets": self.underrun_silence_packets,
            "dropped_frames": self.dropped_frames,
            "queue_frames": len(self._queued_pcma),
            "payload_type": self.payload_type,
            "samples_per_packet": self.samples_per_packet,
            "aes_wrapped": self._encrypt_key is not None,
            "ssrc": self.ssrc,
            "dest": f"{self.dest[0]}:{self.dest[1]}",
        }


def best_local_ip_for(host: str) -> str:
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect((host, 9))
        return probe.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        probe.close()


def _alloc_udp(bind_ip: str) -> socket.socket:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind((bind_ip, 0))
    s.setblocking(False)
    return s


def _h264_parameter_sets(packet: bytes) -> tuple[bytes | None, bytes | None]:
    """Return SPS/PPS NAL units found in one RTP packet."""
    payload = _rtp_payload(packet)
    if not payload:
        return None, None
    nal_type = payload[0] & 0x1F
    if nal_type == 7:
        return payload, None
    if nal_type == 8:
        return None, payload
    if nal_type != 24:  # STAP-A
        return None, None

    sps: bytes | None = None
    pps: bytes | None = None
    pos = 1
    while pos + 2 <= len(payload):
        size = int.from_bytes(payload[pos:pos + 2], "big")
        pos += 2
        if size <= 0 or pos + size > len(payload):
            return None, None
        unit = payload[pos:pos + size]
        pos += size
        unit_type = unit[0] & 0x1F
        if unit_type == 7:
            sps = unit
        elif unit_type == 8:
            pps = unit
    if pos != len(payload):
        return None, None
    return sps, pps


def _h264_fmtp(sps: bytes, pps: bytes) -> str | None:
    """Build an RFC 6184 fmtp from observed parameter sets."""
    if len(sps) < 4 or not pps or (sps[0] & 0x1F) != 7 or (pps[0] & 0x1F) != 8:
        return None
    profile_level_id = sps[1:4].hex()
    sprop = ",".join(
        base64.b64encode(value).decode("ascii") for value in (sps, pps)
    )
    return (
        f"packetization-mode=1;profile-level-id={profile_level_id};"
        f"sprop-parameter-sets={sprop}"
    )


class MediaNegotiationError(RuntimeError):
    """Raised when a media answer cannot be handled without guessing."""


@dataclass(frozen=True, slots=True)
class _NegotiatedMedia:
    """Validated wire/public mapping for one SDP media leg."""

    endpoint: tuple[str, int]
    wire_payload_type: int
    public_payload_type: int
    codec: str
    fmtp: str | None
    crypto_key: bytes | None


def _select_media(
    description: MediaDescription,
    *,
    expected_codec: str,
    public_payload_type: int,
    allowed_directions: frozenset[str],
    session_direction: str = "",
) -> _NegotiatedMedia:
    """Select exactly the supported codec and validate session crypto."""
    if not description.connection_ip or not 0 < description.port <= 65535:
        raise MediaNegotiationError(
            f"{description.media} media has no usable endpoint"
        )
    if (description.proto or "").upper() not in _SUPPORTED_RTP_PROTOCOLS:
        raise MediaNegotiationError(
            f"{description.media} media uses an unsupported RTP protocol"
        )
    direction = (
        description.direction or session_direction or "sendrecv"
    ).casefold()
    if direction not in allowed_directions:
        raise MediaNegotiationError(
            f"{description.media} media has incompatible direction {direction!r}"
        )

    selected_pt: int | None = None
    selected_codec = ""
    for payload_type in description.payload_types:
        codec = description.rtpmap.get(payload_type, "")
        if not codec and payload_type == 8:
            codec = "PCMA/8000"
        if codec.casefold() == expected_codec.casefold():
            selected_pt = payload_type
            selected_codec = codec
            break
    if selected_pt is None:
        raise MediaNegotiationError(
            f"{description.media} media did not negotiate {expected_codec}"
        )

    try:
        crypto = parse_session_crypto(description.crypto)
    except MediaCryptoError as err:
        raise MediaNegotiationError(
            f"{description.media} media crypto is invalid: {err}"
        ) from err
    return _NegotiatedMedia(
        endpoint=(description.connection_ip, description.port),
        wire_payload_type=selected_pt,
        public_payload_type=public_payload_type,
        codec=selected_codec,
        fmtp=description.fmtp.get(selected_pt),
        crypto_key=crypto.key if crypto is not None else None,
    )


def _negotiate_media(
    answer: ParsedSdp | list[MediaDescription],
    profile: MediaProfile,
) -> tuple[_NegotiatedMedia, _NegotiatedMedia]:
    """Return the single PCMA and H.264 legs or fail the session closed."""
    if isinstance(answer, ParsedSdp):
        if answer.crypto:
            raise MediaNegotiationError("session-level crypto is unsupported")
        descriptions = answer.medias
        session_direction = answer.direction
    else:
        descriptions = answer
        session_direction = ""
    audio: _NegotiatedMedia | None = None
    video: _NegotiatedMedia | None = None
    for description in descriptions:
        if not description.connection_ip or not description.port:
            continue
        if description.media == "audio":
            if audio is not None:
                raise MediaNegotiationError("multiple active audio media legs")
            audio = _select_media(
                description,
                expected_codec=profile.audio_codec,
                public_payload_type=profile.public_audio_payload_type,
                allowed_directions=frozenset({"sendrecv"}),
                session_direction=session_direction,
            )
        elif description.media == "video":
            if video is not None:
                raise MediaNegotiationError("multiple active video media legs")
            video = _select_media(
                description,
                expected_codec=profile.video_codec,
                public_payload_type=profile.public_video_payload_type,
                allowed_directions=frozenset({"sendrecv", "sendonly"}),
                session_direction=session_direction,
            )
    if audio is None or video is None:
        missing = "audio" if audio is None else "video"
        raise MediaNegotiationError(f"SDP answer has no supported {missing} leg")
    return audio, video


def _same_udp_source(
    actual: tuple[str, int],
    expected: tuple[str, int],
) -> bool:
    """Compare an RTP datagram source with its negotiated SDP endpoint."""
    if int(actual[1]) != int(expected[1]):
        return False
    try:
        return ipaddress.ip_address(actual[0]) == ipaddress.ip_address(expected[0])
    except ValueError:
        return actual[0].casefold() == expected[0].casefold()


class _RTPProtocol(asyncio.DatagramProtocol):
    """Receive gateway RTP, optionally rewrite PT, hand off to publisher.

    PT rewriting matters because the ABB gateway negotiates one PT in
    SDP but emits a different PT on the wire.  When we ANNOUNCE our
    SDP to go2rtc we pick a single PT; rewriting incoming packets to
    match keeps go2rtc happy.
    """

    def __init__(
        self,
        on_packet: Callable[[bytes], None],
        rewrite_pt: int | None,
        on_first_packet: Callable[[bytes], None] | None,
        label: str = "rtp",
        decrypt_key: bytes | None = None,
        decryptor: Callable[[bytes, bytes], bytes | None] = _decrypt_abb_video_rtp,
        accepted_payload_types: frozenset[int] | set[int] | None = None,
        expected_source: tuple[str, int] | None = None,
        gate_until_sps: bool = False,
        on_parameter_sets: Callable[[bytes, bytes], None] | None = None,
    ) -> None:
        self._on_packet = on_packet
        self._rewrite_pt = rewrite_pt
        self._on_first_packet = on_first_packet
        self.label = label
        self._decrypt_key = decrypt_key
        self._decryptor = decryptor
        self._accepted_payload_types = (
            frozenset(accepted_payload_types)
            if accepted_payload_types is not None
            else None
        )
        self._expected_source = expected_source
        self._gate_until_sps = gate_until_sps
        self._gate_open = not gate_until_sps
        self._on_parameter_sets = on_parameter_sets
        self.sps: bytes | None = None
        self.pps: bytes | None = None
        self.transport: asyncio.DatagramTransport | None = None
        self.packets = 0
        self.bytes_received = 0
        self.last_seq = 0
        self.media_ssrc = 0
        self.payload_types: dict[int, int] = {}
        self.dropped_payload_types: dict[int, int] = {}
        self.dropped_sources = 0
        self.invalid_rtp = 0
        self.rtcp_packets = 0
        self.pre_sps_dropped = 0
        self._rewrites = 0
        self._decrypts = 0
        self._decrypt_failures = 0
        self._forwarded = 0
        self._first_valid_seen = False

    def connection_made(self, transport: asyncio.DatagramTransport) -> None:
        self.transport = transport

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        self.packets += 1
        self.bytes_received += len(data)
        if self._expected_source is not None and not _same_udp_source(
            addr, self._expected_source
        ):
            self.dropped_sources += 1
            if self.dropped_sources == 1:
                _LOGGER.warning(
                    "[abb] media: %s dropping RTP from an unexpected source",
                    self.label,
                )
            return
        if len(data) < 12 or data[0] >> 6 != 2:
            self.invalid_rtp += 1
            return
        if 192 <= data[1] <= 223:
            self.rtcp_packets += 1
            return
        if _rtp_payload_bounds(data) is None:
            self.invalid_rtp += 1
            return

        incoming_pt = data[1] & 0x7F
        self.payload_types[incoming_pt] = self.payload_types.get(incoming_pt, 0) + 1
        if (
            self._accepted_payload_types is not None
            and incoming_pt not in self._accepted_payload_types
        ):
            count = self.dropped_payload_types.get(incoming_pt, 0) + 1
            self.dropped_payload_types[incoming_pt] = count
            if count == 1:
                _LOGGER.info(
                    "[abb] media: %s dropping unnegotiated payload type %d",
                    self.label,
                    incoming_pt,
                )
            return

        if self._decrypt_key is not None:
            clear = self._decryptor(data, self._decrypt_key)
            if clear is None:
                self._decrypt_failures += 1
                if self._decrypt_failures == 1:
                    _LOGGER.warning(
                        "[abb] media: %s AES wrapper did not match RTP packet; "
                        "dropping it",
                        self.label,
                    )
                return
            data = clear
            self._decrypts += 1

        if _rtp_payload_bounds(data) is None:
            self.invalid_rtp += 1
            return
        self.last_seq = struct.unpack_from("!H", data, 2)[0]
        if self.media_ssrc == 0:
            self.media_ssrc = struct.unpack_from("!I", data, 8)[0]
        if not self._first_valid_seen:
            self._first_valid_seen = True
            if self._on_first_packet is not None:
                try:
                    self._on_first_packet(data)
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("on_first_packet handler raised: %s", err)

        if self.label == "video":
            previous = (self.sps, self.pps)
            sps, pps = _h264_parameter_sets(data)
            if sps is not None:
                self.sps = sps
            if pps is not None:
                self.pps = pps
            if (
                previous != (self.sps, self.pps)
                and self.sps is not None
                and self.pps is not None
                and self._on_parameter_sets is not None
            ):
                try:
                    self._on_parameter_sets(self.sps, self.pps)
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("on_parameter_sets handler raised: %s", err)
            if not self._gate_open:
                if self.sps is None:
                    self.pre_sps_dropped += 1
                    return
                self._gate_open = True
                _LOGGER.info(
                    "[abb] media: %s SPS gate opened after dropping %d packet(s)",
                    self.label,
                    self.pre_sps_dropped,
                )

        if self._rewrite_pt is not None and incoming_pt != self._rewrite_pt:
            marker = data[1] & 0x80
            data = (
                bytes((data[0], marker | (self._rewrite_pt & 0x7F)))
                + data[2:]
            )
            self._rewrites += 1
        self._forwarded += 1
        try:
            self._on_packet(data)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("on_packet handler raised: %s", err)

    @property
    def gate_open(self) -> bool:
        """Return whether video is allowed past the SPS gate."""
        return self._gate_open

    def error_received(self, exc: Exception) -> None:
        _LOGGER.debug("RTP datagram error: %s", exc)


@dataclass
class _MediaEndpoints:
    audio: tuple[str, int] | None
    video: tuple[str, int] | None


class StreamSession:
    """One SIP call + RTP receivers + RTSP publisher to go2rtc.

    Responsibilities:

    * dial the gateway, advertise our UDP ports
    * receive video/audio RTP on those ports
    * forward each packet over an RTSP/TCP-interleaved connection to
      go2rtc (which then serves it as ``rtsp://...`` to its consumers
      and via its WebRTC pipeline to the browser)
    """

    def __init__(
        self,
        *,
        dialer: IntercomDialer,
        door: Door,
        gateway_host: str,
        camera_index: int | None = None,
        incoming_listener: Any | None = None,
        pickup_allowed: Callable[[], bool] | None = None,
        on_call_ended: Callable[[str, str], None] | None = None,
        on_video_packet: Callable[[bytes], None] | None = None,
        on_audio_packet: Callable[[bytes], None] | None = None,
        media_profile: MediaProfile,
    ) -> None:
        self._dialer = dialer
        self._door = door
        self._gateway_host = gateway_host
        self._camera_index = camera_index
        self._incoming_listener = incoming_listener
        self._pickup_allowed = pickup_allowed
        self._on_call_ended = on_call_ended
        self._on_video_packet = on_video_packet
        self._on_audio_packet = on_audio_packet
        self._media_profile = media_profile

        self._media_ip = ""
        self._video_sock: socket.socket | None = None
        self._audio_sock: socket.socket | None = None
        self._video_proto: _RTPProtocol | None = None
        self._audio_proto: _RTPProtocol | None = None
        self._video_transport: asyncio.DatagramTransport | None = None
        self._audio_transport: asyncio.DatagramTransport | None = None
        self._call: CallState | None = None
        self._accepted_incoming_call_id: str | None = None
        self._accepted_incoming_ack_received: bool | None = None
        self._incoming_end_task: asyncio.Task | None = None
        self._outbound_end_task: asyncio.Task | None = None
        self._endpoints = _MediaEndpoints(None, None)
        self._video_codec = media_profile.video_codec
        self._video_fmtp: str | None = None
        self._video_sps: bytes | None = None
        self._video_pps: bytes | None = None
        self._video_decrypt_key: bytes | None = None
        self._audio_decrypt_key: bytes | None = None
        self._remote_audio_pt = media_profile.public_audio_payload_type
        self._remote_video_pt = media_profile.public_video_payload_type
        self._talk_sender: _PCMATalkSender | None = None

        self._stop = asyncio.Event()
        self._close_lock = asyncio.Lock()
        self._keepalive_task: asyncio.Task | None = None
        self._rtcp_task: asyncio.Task | None = None
        self._stats_task: asyncio.Task | None = None
        self._keyframe_task: asyncio.Task | None = None
        self._fir_sequence = 0
        self._open_generation = 0

    @property
    def active(self) -> bool:
        return self._call is not None

    @property
    def video_codec(self) -> str:
        return self._video_codec

    @property
    def video_fmtp(self) -> str | None:
        return self._video_fmtp

    @property
    def talkback_ready(self) -> bool:
        return self._talk_sender is not None and self._talk_sender.active

    def talkback_stats(self) -> dict[str, Any]:
        sender = self._talk_sender
        if sender is None:
            return {"active": False, "talking": False}
        return sender.stats()

    def set_packet_handlers(
        self,
        on_video: Callable[[bytes], None] | None,
        on_audio: Callable[[bytes], None] | None,
    ) -> None:
        """Replace the per-packet RTP handlers (used by the RTSP server)."""
        self._on_video_packet = on_video
        self._on_audio_packet = on_audio

    async def open(self) -> None:
        """Open one media session and roll every partial failure back."""
        async with self._close_lock:
            if self.active:
                return
            self._open_generation += 1
            try:
                await self._open()
            except asyncio.CancelledError:
                cleanup = asyncio.create_task(
                    self._close(),
                    name=f"abb_cancelled_open_cleanup_{self._door.station_id}",
                )
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError:
                    await cleanup
                raise
            except Exception:
                await self._close()
                raise

    async def _open(self) -> None:
        """Dial gateway and start receiving RTP."""
        loop = asyncio.get_running_loop()
        self._stop.clear()
        self._accepted_incoming_call_id = None
        self._accepted_incoming_ack_received = None

        self._media_ip = best_local_ip_for(self._gateway_host)
        self._video_sock = _alloc_udp(self._media_ip)
        self._audio_sock = _alloc_udp(self._media_ip)
        offer_audio_port = self._audio_sock.getsockname()[1]
        offer_video_port = self._video_sock.getsockname()[1]

        call = await self._accept_incoming_call_if_pending(
            audio_port=offer_audio_port,
            video_port=offer_video_port,
        )
        accepted_incoming = call is not None
        if call is None:
            _LOGGER.info(
                "[abb] media: dialing gateway for door=%s media_ip=%s "
                "audio_port=%d video_port=%d camera_index=%s",
                self._door.name, self._media_ip,
                offer_audio_port, offer_video_port,
                self._camera_index if self._camera_index is not None else "default",
            )
            call = await self._dialer.dial(
                self._door,
                audio_port=offer_audio_port,
                video_port=offer_video_port,
            )
        else:
            _LOGGER.info(
                "[abb] media: using accepted incoming gateway call for door=%s "
                "call_id=%s ack=%s media_ip=%s audio_port=%d video_port=%d",
                self._door.name,
                call.call_id,
                self._accepted_incoming_ack_received,
                self._media_ip,
                offer_audio_port,
                offer_video_port,
            )
        self._call = call
        if accepted_incoming:
            self._start_incoming_end_watcher(call.call_id)
        else:
            self._start_outbound_end_watcher(call.call_id)
        if self._camera_index is not None and self._accepted_incoming_call_id is None:
            switch_body = f"d:{self._camera_index}"
            _LOGGER.info(
                "[abb] media: selecting camera index %d for door=%s "
                "call_id=%s body=%r",
                self._camera_index, self._door.name, call.call_id, switch_body,
            )
            try:
                response = await self._dialer.send_active_message(
                    switch_body, timeout=3.0
                )
                if response is None:
                    _LOGGER.warning(
                        "[abb] media: camera index %d switch timed out for "
                        "door=%s call_id=%s; continuing stream so logs show RTP",
                        self._camera_index, self._door.name, call.call_id,
                    )
                else:
                    _LOGGER.info(
                        "[abb] media: camera index %d switch accepted for "
                        "door=%s call_id=%s response=%s",
                        self._camera_index, self._door.name, call.call_id,
                        response.start_line,
                    )
            except Exception as err:  # noqa: BLE001
                _LOGGER.exception(
                    "[abb] media: camera index %d switch failed for door=%s "
                    "call_id=%s body=%r; continuing default video: %s",
                    self._camera_index, self._door.name, call.call_id,
                    switch_body, err,
                )

        negotiated_audio, negotiated_video = _negotiate_media(
            call.answer,
            self._media_profile,
        )
        self._endpoints = _MediaEndpoints(
            audio=negotiated_audio.endpoint,
            video=negotiated_video.endpoint,
        )
        self._remote_audio_pt = negotiated_audio.wire_payload_type
        self._remote_video_pt = negotiated_video.wire_payload_type
        self._audio_decrypt_key = negotiated_audio.crypto_key
        self._video_decrypt_key = negotiated_video.crypto_key
        self._video_codec = negotiated_video.codec
        if (
            negotiated_video.fmtp
            and (self._video_sps is None or self._video_pps is None)
        ):
            self._video_fmtp = negotiated_video.fmtp
        _LOGGER.info(
            "[abb] media: negotiated PCMA pt=%d->%d encrypted=%s and "
            "H264 pt=%d->%d encrypted=%s for %s",
            negotiated_audio.wire_payload_type,
            negotiated_audio.public_payload_type,
            negotiated_audio.crypto_key is not None,
            negotiated_video.wire_payload_type,
            negotiated_video.public_payload_type,
            negotiated_video.crypto_key is not None,
            self._door.name,
        )

        def _video_first(data: bytes) -> None:
            _LOGGER.info(
                "[abb] media: first video RTP packet for %s camera_index=%s "
                "(%d bytes)",
                self._door.name,
                self._camera_index if self._camera_index is not None else "default",
                len(data),
            )
            if self._video_transport is None and self._video_proto is not None:
                self._video_transport = self._video_proto.transport
            if self._endpoints.video and self._video_transport:
                ssrc = (
                    struct.unpack_from("!I", data, 8)[0]
                    if len(data) >= 12 else 0
                )
                self._send_keyframe_feedback(
                    ssrc,
                    include_fir=self._media_profile.request_keyframes_until_sps,
                )
                if (
                    self._media_profile.request_keyframes_until_sps
                    and self._keyframe_task is None
                ):
                    generation = self._open_generation
                    self._keyframe_task = asyncio.create_task(
                        self._keyframe_request_loop(generation),
                        name=f"abb_keyframe_{self._door.station_id}",
                    )

        def _on_video(packet: bytes) -> None:
            cb = self._on_video_packet
            if cb is not None:
                cb(packet)

        def _on_audio(packet: bytes) -> None:
            cb = self._on_audio_packet
            if cb is not None:
                cb(packet)

        self._video_proto = _RTPProtocol(
            on_packet=_on_video,
            rewrite_pt=negotiated_video.public_payload_type,
            on_first_packet=_video_first,
            label="video",
            decrypt_key=self._video_decrypt_key,
            accepted_payload_types=self._media_profile.accepted_video_payload_types(
                negotiated_video.wire_payload_type
            ),
            expected_source=negotiated_video.endpoint,
            gate_until_sps=self._media_profile.gate_until_sps,
            on_parameter_sets=self._cache_h264_parameters,
        )
        self._video_transport, _ = await loop.create_datagram_endpoint(
            lambda: self._video_proto, sock=self._video_sock
        )

        self._audio_proto = _RTPProtocol(
            on_packet=_on_audio,
            rewrite_pt=negotiated_audio.public_payload_type,
            on_first_packet=None,
            label="audio",
            decrypt_key=self._audio_decrypt_key,
            decryptor=lambda packet, key: _decrypt_abb_audio_rtp(
                packet,
                key,
                expected_samples=self._media_profile.samples_per_packet,
            ),
            accepted_payload_types=self._media_profile.accepted_audio_payload_types(
                negotiated_audio.wire_payload_type
            ),
            expected_source=negotiated_audio.endpoint,
        )
        self._audio_transport, _ = await loop.create_datagram_endpoint(
            lambda: self._audio_proto, sock=self._audio_sock
        )

        # Punch only the video leg.  Audio starts with the first explicit
        # talkback packet; sending even nominal PCMA silence can audibly open
        # the outdoor station's amplifier while a user is only watching video.
        if self._endpoints.video:
            await self._punch(
                self._video_transport, self._endpoints.video, pt=self._remote_video_pt
            )

        if self._audio_transport is not None and self._endpoints.audio is not None:
            self._talk_sender = _PCMATalkSender(
                self._audio_transport,
                self._endpoints.audio,
                payload_type=self._remote_audio_pt,
                samples_per_packet=self._media_profile.samples_per_packet,
                packet_rate=self._media_profile.packets_per_second,
                encrypt_key=self._audio_decrypt_key,
            )
            await self._talk_sender.start()
            _LOGGER.info(
                "[abb] media: talkback RTP leg ready for %s -> %s:%d pt=%d "
                "samples_per_packet=%d aes_wrapped=%s",
                self._door.name,
                self._endpoints.audio[0],
                self._endpoints.audio[1],
                self._remote_audio_pt,
                self._talk_sender.samples_per_packet,
                self._audio_decrypt_key is not None,
            )

        self._keepalive_task = asyncio.create_task(
            self._keepalive_loop(),
            name=f"abb_keepalive_{self._door.station_id}",
        )
        self._rtcp_task = asyncio.create_task(
            self._rtcp_loop(),
            name=f"abb_rtcp_{self._door.station_id}",
        )
        self._stats_task = asyncio.create_task(
            self._stats_loop(),
            name=f"abb_stats_{self._door.station_id}",
        )

    def _cache_h264_parameters(
        self,
        sps: bytes | None,
        pps: bytes | None,
    ) -> None:
        """Cache validated in-band parameter sets without logging their bytes."""
        if sps is not None:
            self._video_sps = sps
        if pps is not None:
            self._video_pps = pps
        if self._video_sps is None or self._video_pps is None:
            return
        fmtp = _h264_fmtp(self._video_sps, self._video_pps)
        if fmtp is None or fmtp == self._video_fmtp:
            return
        self._video_fmtp = fmtp
        _LOGGER.info(
            "[abb] media: cached H.264 parameters for %s "
            "profile_level_id=%s sps_bytes=%d pps_bytes=%d",
            self._door.name,
            self._video_sps[1:4].hex(),
            len(self._video_sps),
            len(self._video_pps),
        )

    def _observe_h264_parameters(self, packet: bytes) -> None:
        """Compatibility helper used by focused packet-parser tests."""
        sps, pps = _h264_parameter_sets(packet)
        self._cache_h264_parameters(sps, pps)

    def _send_keyframe_feedback(self, media_ssrc: int, *, include_fir: bool) -> None:
        """Request a decodable H.264 boundary from the negotiated endpoint."""
        if (
            not media_ssrc
            or self._video_transport is None
            or self._endpoints.video is None
        ):
            return
        packets = [_build_rtcp_pli(0xCAFEBABE, media_ssrc)]
        if include_fir:
            packets.append(
                _build_rtcp_fir(0xCAFEBABE, media_ssrc, self._fir_sequence)
            )
            self._fir_sequence = (self._fir_sequence + 1) & 0xFF
        for packet in packets:
            try:
                self._video_transport.sendto(packet, self._endpoints.video)
            except OSError:
                return

    async def _keyframe_request_loop(self, generation: int) -> None:
        """Send bounded PLI/FIR retries until the session observes SPS."""
        try:
            for _attempt in range(_MAX_KEYFRAME_REQUESTS):
                try:
                    await asyncio.wait_for(
                        self._stop.wait(),
                        timeout=_KEYFRAME_REQUEST_INTERVAL,
                    )
                    return
                except asyncio.TimeoutError:
                    pass
                if generation != self._open_generation:
                    return
                video = self._video_proto
                if video is None or video.gate_open:
                    return
                self._send_keyframe_feedback(
                    video.media_ssrc,
                    include_fir=True,
                )
        finally:
            if self._keyframe_task is asyncio.current_task():
                self._keyframe_task = None

    def _start_incoming_end_watcher(self, call_id: str) -> None:
        listener = self._incoming_listener
        wait_end = getattr(listener, "wait_accepted_call_end", None)
        if not callable(wait_end):
            return
        if self._incoming_end_task is not None:
            self._incoming_end_task.cancel()

        async def _watch() -> None:
            try:
                reason = await wait_end(call_id)
            except asyncio.CancelledError:
                return
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("[abb] media: incoming end watcher failed: %s", err)
                return
            if self._call is None or self._call.call_id != call_id:
                return
            _LOGGER.info(
                "[abb] media: incoming call ended by SIP dialog call_id=%s reason=%s",
                call_id,
                reason,
            )
            await self.close()
            self._notify_call_ended(call_id, reason)

        self._incoming_end_task = asyncio.create_task(
            _watch(), name=f"abb_incoming_call_end_{self._door.station_id}"
        )

    def _start_outbound_end_watcher(self, call_id: str) -> None:
        wait_end = getattr(self._dialer, "wait_call_end", None)
        if not callable(wait_end):
            return
        if self._outbound_end_task is not None:
            self._outbound_end_task.cancel()

        async def _watch() -> None:
            try:
                reason = await wait_end(call_id)
            except asyncio.CancelledError:
                return
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("[abb] media: outbound end watcher failed: %s", err)
                return
            if self._call is None or self._call.call_id != call_id:
                return
            _LOGGER.info(
                "[abb] media: outbound call ended by SIP dialog call_id=%s reason=%s",
                call_id,
                reason,
            )
            await self.close()
            self._notify_call_ended(call_id, reason)

        self._outbound_end_task = asyncio.create_task(
            _watch(), name=f"abb_outbound_call_end_{self._door.station_id}"
        )

    def _notify_call_ended(self, call_id: str, reason: str) -> None:
        if self._on_call_ended is None:
            return
        try:
            self._on_call_ended(call_id, reason)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("[abb] media: call-ended callback failed: %s", err)

    async def _accept_incoming_call_if_pending(
        self,
        *,
        audio_port: int,
        video_port: int,
    ) -> CallState | None:
        """Prefer answering the ringing INVITE over dialing the station again."""
        listener = self._incoming_listener
        station_id = str(self._door.station_id or "").strip()
        if listener is None or not station_id:
            return None
        pending_call_for_station = getattr(listener, "pending_call_for_station", None)
        had_pending_call = bool(
            callable(pending_call_for_station)
            and pending_call_for_station(station_id)
        )
        if (
            had_pending_call
            and self._pickup_allowed is not None
            and not self._pickup_allowed()
        ):
            _LOGGER.info(
                "[abb] media: refusing incoming pickup for door=%s station=%s "
                "because pickup is disabled",
                self._door.name,
                station_id,
            )
            raise RuntimeError("ABB Welcome incoming-call pickup is disabled")
        accept = getattr(listener, "accept_pending_call", None)
        if not callable(accept):
            return None
        try:
            accepted = await accept(
                station_id=station_id,
                media_ip=self._media_ip,
                audio_port=audio_port,
                video_port=video_port,
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.exception(
                "[abb] media: failed to accept incoming call for door=%s "
                "station=%s; refusing an outbound fallback: %s",
                self._door.name,
                station_id,
                err,
            )
            raise RuntimeError("incoming ABB media call could not be accepted") from err
        if accepted is None:
            if had_pending_call:
                raise RuntimeError(
                    "pending ABB media call disappeared before it was accepted"
                )
            return None
        self._accepted_incoming_call_id = accepted.call_id
        self._accepted_incoming_ack_received = accepted.ack_received
        return CallState(
            door=self._door,
            call_id=accepted.call_id,
            local_tag=accepted.local_tag,
            remote_tag=accepted.remote_tag,
            invite_cseq=accepted.invite_cseq,
            request_uri=accepted.caller_uri,
            remote_contact=accepted.remote_contact,
            audio_local_port=accepted.audio_local_port,
            video_local_port=accepted.video_local_port,
            answer=accepted.remote_sdp,
        )

    async def close(self) -> None:
        """Close idempotently even when SIP and RTSP teardown race."""
        async with self._close_lock:
            await self._close()

    async def _close(self) -> None:
        current_task = asyncio.current_task()
        self._open_generation += 1
        _LOGGER.info(
            "[abb] media: closing stream for %s "
            "camera_index=%s (video_pkts=%d audio_pkts=%d video_rewrites=%d "
            "video_decrypts=%d video_decrypt_failures=%d audio_decrypts=%d "
            "audio_decrypt_failures=%d)",
            self._door.name,
            self._camera_index if self._camera_index is not None else "default",
            self._video_proto.packets if self._video_proto else 0,
            self._audio_proto.packets if self._audio_proto else 0,
            self._video_proto._rewrites if self._video_proto else 0,
            self._video_proto._decrypts if self._video_proto else 0,
            self._video_proto._decrypt_failures if self._video_proto else 0,
            self._audio_proto._decrypts if self._audio_proto else 0,
            self._audio_proto._decrypt_failures if self._audio_proto else 0,
        )
        if (
            self._incoming_end_task is not None
            and self._incoming_end_task is not current_task
        ):
            self._incoming_end_task.cancel()
            try:
                await self._incoming_end_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self._incoming_end_task = None
        if (
            self._outbound_end_task is not None
            and self._outbound_end_task is not current_task
        ):
            self._outbound_end_task.cancel()
            try:
                await self._outbound_end_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self._outbound_end_task = None

        self._stop.set()
        for t in (
            self._keepalive_task,
            self._rtcp_task,
            self._stats_task,
            self._keyframe_task,
        ):
            if t is not None:
                t.cancel()
                try:
                    await t
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
        self._keepalive_task = self._rtcp_task = self._stats_task = None
        self._keyframe_task = None

        if self._talk_sender is not None:
            await self._talk_sender.stop()
            self._talk_sender = None

        for tr in (self._video_transport, self._audio_transport):
            if tr is not None:
                tr.close()
        for media_socket in (self._video_sock, self._audio_sock):
            if media_socket is not None:
                try:
                    media_socket.close()
                except OSError:
                    pass
        self._video_transport = self._audio_transport = None
        self._video_sock = self._audio_sock = None
        self._video_proto = self._audio_proto = None

        if self._call is not None:
            try:
                # Scope the hangup to *our* call_id.  Another camera
                # may have replaced the dialer's call between when we
                # dialed and now (the dialer auto-bumps the previous
                # call); without this scope our close() would BYE the
                # successor's call by accident.
                if self._accepted_incoming_call_id is not None:
                    listener = self._incoming_listener
                    hangup = getattr(listener, "hangup_accepted_call", None)
                    if callable(hangup):
                        await hangup(self._accepted_incoming_call_id)
                else:
                    await self._dialer.hangup(call_id=self._call.call_id)
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("[abb] media: hangup failed: %s", err)
            self._call = None
            self._accepted_incoming_call_id = None
            self._accepted_incoming_ack_received = None

        self._endpoints = _MediaEndpoints(None, None)
        self._video_decrypt_key = None
        self._audio_decrypt_key = None

    def start_talkback(self) -> dict[str, Any]:
        sender = self._talk_sender
        if sender is None or not sender.active:
            raise RuntimeError("talkback is not ready; open the camera stream first")
        sender.start_talk()
        return sender.stats()

    def stop_talkback(self) -> dict[str, Any]:
        sender = self._talk_sender
        if sender is None:
            return {"active": False, "talking": False}
        sender.stop_talk()
        return sender.stats()

    def feed_talkback_pcm16le(self, pcm: bytes) -> dict[str, Any]:
        sender = self._talk_sender
        if sender is None or not sender.active:
            raise RuntimeError("talkback is not ready; open the camera stream first")
        queued = sender.feed_pcm16le(pcm)
        stats = sender.stats()
        stats["queued_frames_now"] = queued
        return stats

    def feed_talkback_pcma(self, pcma: bytes) -> dict[str, Any]:
        """Queue already encoded PCMA from a negotiated ONVIF backchannel."""
        sender = self._talk_sender
        if sender is None or not sender.active:
            raise RuntimeError("talkback is not ready; open the camera stream first")
        queued = sender.feed_pcma(pcma)
        stats = sender.stats()
        stats["queued_frames_now"] = queued
        return stats

    async def send_talkback_tone(
        self,
        *,
        duration_ms: int = 1200,
        frequency_hz: int = 880,
        amplitude: float = 0.35,
    ) -> dict[str, Any]:
        sender = self._talk_sender
        if sender is None or not sender.active:
            raise RuntimeError("talkback is not ready; open the camera stream first")
        duration_ms = max(100, min(int(duration_ms), 5000))
        frequency_hz = max(100, min(int(frequency_hz), 3000))
        amplitude = max(0.0, min(float(amplitude), 1.0))
        sample_rate = self._media_profile.audio_clock_rate
        samples_per_frame = self._media_profile.samples_per_packet
        packet_interval = 1.0 / self._media_profile.packets_per_second
        frames = max(
            1,
            math.ceil(duration_ms * self._media_profile.packets_per_second / 1000),
        )

        sender.start_talk()
        try:
            for frame_no in range(frames):
                frame = bytearray(samples_per_frame * 2)
                base = frame_no * samples_per_frame
                for i in range(samples_per_frame):
                    t = (base + i) / sample_rate
                    sample = int(
                        math.sin(2 * math.pi * frequency_hz * t)
                        * amplitude
                        * 32767
                    )
                    frame[i * 2 : i * 2 + 2] = sample.to_bytes(
                        2, "little", signed=True
                    )
                sender.feed_pcm16le(bytes(frame))
                await asyncio.sleep(packet_interval)
            await sender.drain()
        finally:
            sender.stop_talk()
        return sender.stats()

    async def _punch(
        self,
        transport: asyncio.DatagramTransport,
        dest: tuple[str, int],
        *,
        pt: int = 0,
    ) -> None:
        for i in range(6):
            try:
                transport.sendto(_build_rtp_keepalive(i, pt=pt), dest)
            except OSError:
                break

    async def _keepalive_loop(self) -> None:
        seq = 6
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=_KEEPALIVE_INTERVAL)
                return
            except asyncio.TimeoutError:
                pass
            for transport, dest, pt in (
                (
                    None if self._talk_sender is not None else self._audio_transport,
                    self._endpoints.audio,
                    self._remote_audio_pt,
                ),
                (self._video_transport, self._endpoints.video, self._remote_video_pt),
            ):
                if transport is None or dest is None:
                    continue
                try:
                    transport.sendto(_build_rtp_keepalive(seq, pt=pt), dest)
                except OSError:
                    pass
                seq = (seq + 1) & 0xFFFF

    async def _rtcp_loop(self) -> None:
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=_RTCP_INTERVAL)
                return
            except asyncio.TimeoutError:
                pass
            vp = self._video_proto
            if (
                vp is None
                or self._video_transport is None
                or self._endpoints.video is None
                or vp.media_ssrc == 0
            ):
                continue
            try:
                self._video_transport.sendto(
                    _build_rtcp_rr(0xCAFEBABE, vp.media_ssrc, vp.last_seq),
                    self._endpoints.video,
                )
            except OSError:
                pass

    async def _stats_loop(self) -> None:
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=10.0)
                return
            except asyncio.TimeoutError:
                pass
            vp = self._video_proto
            ap = self._audio_proto
            _LOGGER.info(
                "[abb] media stats %s camera_index=%s: video pkts=%d pts=%s "
                "video_rewrites=%d video_decrypts=%d video_decrypt_failures=%d "
                "audio_pkts=%d audio_decrypts=%d audio_decrypt_failures=%d",
                self._door.name,
                self._camera_index if self._camera_index is not None else "default",
                vp.packets if vp else 0,
                dict(vp.payload_types) if vp else {},
                vp._rewrites if vp else 0,
                vp._decrypts if vp else 0,
                vp._decrypt_failures if vp else 0,
                ap.packets if ap else 0,
                ap._decrypts if ap else 0,
                ap._decrypt_failures if ap else 0,
            )
            if self._talk_sender is not None:
                _LOGGER.info(
                    "[abb] talkback stats %s camera_index=%s: %s",
                    self._door.name,
                    self._camera_index if self._camera_index is not None else "default",
                    self._talk_sender.stats(),
                )

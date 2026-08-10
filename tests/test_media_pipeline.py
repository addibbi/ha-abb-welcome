"""Protocol-level tests for the SIP/RTP media pipeline."""

from __future__ import annotations

import asyncio
import socket
import struct
from unittest.mock import patch

import pytest
from conftest import load_modules
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

modules = load_modules("gateway_profile", "media_pipeline")
gateway_profile = modules["gateway_profile"]
mp = modules["media_pipeline"]


def _media_profile(
    *,
    samples_per_packet: int = 80,
    packets_per_second: int = 100,
    gate_until_sps: bool = False,
    request_keyframes_until_sps: bool = False,
) -> gateway_profile.MediaProfile:
    """Build a focused media profile with a valid 8 kHz cadence."""
    return gateway_profile.MediaProfile(
        key=f"test_{samples_per_packet}_{packets_per_second}",
        audio_clock_rate=8000,
        samples_per_packet=samples_per_packet,
        packets_per_second=packets_per_second,
        gate_until_sps=gate_until_sps,
        request_keyframes_until_sps=request_keyframes_until_sps,
    )


def _media_descriptions(
    *,
    audio_proto: str = "RTP/AVP",
    video_proto: str = "RTP/AVP",
    audio_direction: str = "sendrecv",
    video_direction: str = "sendrecv",
) -> list[mp.MediaDescription]:
    """Build one otherwise-valid PCMA/H.264 SDP answer."""
    audio = mp.MediaDescription(
        media="audio",
        port=4000,
        proto=audio_proto,
        payload_types=[8],
        connection_ip="192.0.2.10",
        rtpmap={8: "PCMA/8000"},
        direction=audio_direction,
    )
    video = mp.MediaDescription(
        media="video",
        port=4002,
        proto=video_proto,
        payload_types=[102],
        connection_ip="192.0.2.10",
        rtpmap={102: "H264/90000"},
        direction=video_direction,
    )
    return [audio, video]


def _rtp_packet(
    payload: bytes,
    *,
    seq: int = 1,
    pt: int = 102,
    marker: bool = False,
    timestamp: int = 9000,
    ssrc: int = 1234,
    csrcs: tuple[int, ...] = (),
    extension: bytes = b"",
    padding: int = 0,
) -> bytes:
    """Build one RTP packet with optional variable header fields."""
    assert len(csrcs) <= 15
    assert not extension or len(extension) % 4 == 0
    assert 0 <= padding <= 255
    first = 0x80 | len(csrcs)
    if extension:
        first |= 0x10
    if padding:
        first |= 0x20
    second = (0x80 if marker else 0) | (pt & 0x7F)
    packet = bytearray(struct.pack("!BBHII", first, second, seq, timestamp, ssrc))
    for csrc in csrcs:
        packet.extend(struct.pack("!I", csrc))
    if extension:
        packet.extend(struct.pack("!HH", 0xBEDE, len(extension) // 4))
        packet.extend(extension)
    packet.extend(payload)
    if padding:
        packet.extend(b"\x00" * (padding - 1))
        packet.append(padding)
    return bytes(packet)


def _aes_envelope(
    clear: bytes,
    key: bytes,
    *,
    declared_length: int | None = None,
    padded_clear: bytes | None = None,
) -> bytes:
    """Independently build the ABB u16/AES-ECB payload envelope."""
    if padded_clear is None:
        padded_clear = clear + (b"\x00" * (-len(clear) % 16))
    assert len(padded_clear) % 16 == 0
    encryptor = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    ciphertext = encryptor.update(padded_clear) + encryptor.finalize()
    length = len(clear) if declared_length is None else declared_length
    return length.to_bytes(2, "big") + ciphertext


@pytest.mark.parametrize(
    "clear",
    [
        b"x",
        bytes(range(16)),
        bytes(range(17)),
        bytes(range(80)),
        bytes(range(81)),
    ],
)
def test_abb_aes_envelope_round_trip_and_padding(clear: bytes) -> None:
    key = b"0123456789ABCDEF"

    wrapped = mp._encrypt_abb_payload(clear, key)

    assert wrapped == _aes_envelope(clear, key)
    assert mp._decrypt_abb_payload(wrapped, key) == clear


def test_abb_aes_envelope_rejects_invalid_lengths_and_padding() -> None:
    key = b"0123456789ABCDEF"
    clear = b"abc"
    nonzero_padding = clear + (b"\x00" * 12) + b"\x01"

    invalid = [
        b"",
        b"\x00\x01short",
        b"\x00\x00" + (b"\x00" * 16),
        b"\x00\x11" + (b"\x00" * 16),
        b"\x00\x10" + (b"\x00" * 32),
        b"\x00\x01" + (b"\x00" * 17),
        _aes_envelope(clear, key, padded_clear=nonzero_padding),
    ]

    assert all(mp._decrypt_abb_payload(payload, key) is None for payload in invalid)
    with pytest.raises(ValueError):
        mp._encrypt_abb_payload(b"", key)
    with pytest.raises(ValueError):
        mp._encrypt_abb_payload(b"x" * 65536, key)


def test_rtp_payload_parses_variable_header_and_padding() -> None:
    packet = _rtp_packet(
        b"payload",
        seq=42,
        marker=True,
        csrcs=(0x01020304, 0x05060708),
        extension=b"\x10\x20\x30\x40\x50\x60\x70\x80",
        padding=4,
    )

    bounds = mp._rtp_payload_bounds(packet)

    assert bounds is not None
    assert bounds == (32, 39)
    assert mp._rtp_payload(packet) == b"payload"


@pytest.mark.parametrize(
    "packet",
    [
        b"",
        b"\x40" + (b"\x00" * 11),
        bytes((0x81, 96)) + (b"\x00" * 10),
        bytes((0x90, 96)) + (b"\x00" * 10),
        bytes((0x90, 96))
        + (b"\x00" * 10)
        + struct.pack("!HH", 0xBEDE, 2)
        + (b"\x00" * 4),
        bytes((0xA0, 96)) + (b"\x00" * 10) + b"\x00",
        bytes((0xA0, 96)) + (b"\x00" * 10) + b"\x0d",
    ],
)
def test_rtp_payload_rejects_malformed_headers(packet: bytes) -> None:
    assert mp._rtp_payload_bounds(packet) is None
    assert mp._rtp_payload(packet) is None


def test_abb_audio_decrypt_preserves_variable_rtp_header() -> None:
    key = b"0123456789ABCDEF"
    clear = bytes(range(80))
    encrypted = _rtp_packet(
        _aes_envelope(clear, key),
        seq=42,
        pt=8,
        marker=True,
        csrcs=(0x01020304,),
        extension=b"\x05\x06\x07\x08",
        padding=4,
    )

    decrypted = mp._decrypt_abb_audio_rtp(encrypted, key, expected_samples=80)

    assert decrypted == _rtp_packet(
        clear,
        seq=42,
        pt=8,
        marker=True,
        csrcs=(0x01020304,),
        extension=b"\x05\x06\x07\x08",
    )
    assert decrypted is not None
    assert decrypted[0] & 0x20 == 0
    assert mp._decrypt_abb_audio_rtp(encrypted, key, expected_samples=160) is None


def test_abb_video_decrypt_validates_clear_h264_payload() -> None:
    key = b"0123456789ABCDEF"
    valid = b"\x7c\x85" + bytes(range(1, 32))
    forbidden_bit = b"\xe7" + bytes(range(16))
    reserved_nal_type = b"\x1e" + bytes(range(16))

    decrypted = mp._decrypt_abb_video_rtp(
        _rtp_packet(_aes_envelope(valid, key)), key
    )

    assert decrypted is not None
    assert mp._rtp_payload(decrypted) == valid
    assert (
        mp._decrypt_abb_video_rtp(
            _rtp_packet(_aes_envelope(forbidden_bit, key)), key
        )
        is None
    )
    assert (
        mp._decrypt_abb_video_rtp(
            _rtp_packet(_aes_envelope(reserved_nal_type, key)), key
        )
        is None
    )


def test_h264_parameter_sets_use_full_rtp_header_length() -> None:
    packets = [
        _rtp_packet(b"\x67\x42\xe0\x1f", seq=1),
        _rtp_packet(
            b"\x68\xce\x06\xe2",
            seq=2,
            csrcs=(0x0318A4BC,),
            extension=b"\x00" * 4,
        ),
    ]

    assert mp._h264_parameter_sets(packets[0]) == (b"\x67\x42\xe0\x1f", None)
    assert mp._h264_parameter_sets(packets[1]) == (None, b"\x68\xce\x06\xe2")


def test_h264_parameter_sets_parse_stap_a_and_build_fmtp() -> None:
    sps = b"\x67\x42\x40\x1e\xa6\x80\xa0\x3d\x90"
    pps = b"\x68\xce\x30\xa4\x80"
    stap = (
        b"\x78"
        + len(sps).to_bytes(2, "big")
        + sps
        + len(pps).to_bytes(2, "big")
        + pps
    )

    assert mp._h264_parameter_sets(_rtp_packet(stap, extension=b"\x00" * 4)) == (
        sps,
        pps,
    )
    assert mp._h264_fmtp(sps, pps) == (
        "packetization-mode=1;profile-level-id=42401e;"
        "sprop-parameter-sets=Z0JAHqaAoD2Q,aM4wpIA="
    )


def test_h264_parameter_sets_reject_malformed_stap_a() -> None:
    malformed = b"\x78\x00\x10\x67\x42"
    assert mp._h264_parameter_sets(_rtp_packet(malformed)) == (None, None)


def test_stream_session_caches_observed_h264_fmtp() -> None:
    session = mp.StreamSession(
        dialer=object(),
        door=mp.Door("Front door", "sip:front@example.test", "front"),
        gateway_host="192.0.2.1",
        media_profile=_media_profile(),
    )
    sps = b"\x67\x42\x40\x1e\xa6\x80\xa0\x3d\x90"
    pps = b"\x68\xce\x30\xa4\x80"

    session._observe_h264_parameters(_rtp_packet(sps))
    assert session.video_fmtp is None
    session._observe_h264_parameters(_rtp_packet(pps))

    assert session.video_fmtp == (
        "packetization-mode=1;profile-level-id=42401e;"
        "sprop-parameter-sets=Z0JAHqaAoD2Q,aM4wpIA="
    )


@pytest.mark.parametrize("leg", ["audio", "video"])
@pytest.mark.parametrize(
    "protocol",
    ["RTP/SAVP", "RTP/SAVPF", "UDP/TLS/RTP/SAVPF", "TCP/RTP/AVP", ""],
)
def test_negotiate_media_rejects_unsupported_rtp_protocol(
    leg: str,
    protocol: str,
) -> None:
    kwargs = {f"{leg}_proto": protocol}

    with pytest.raises(mp.MediaNegotiationError, match="unsupported RTP protocol"):
        mp._negotiate_media(_media_descriptions(**kwargs), _media_profile())


@pytest.mark.parametrize("audio_proto", ["RTP/AVP", "RTP/AVPF", "rtp/avp"])
@pytest.mark.parametrize("video_proto", ["RTP/AVP", "RTP/AVPF", "rtp/avpf"])
@pytest.mark.parametrize("video_direction", ["sendrecv", "sendonly", ""])
def test_negotiate_media_accepts_supported_protocols_and_directions(
    audio_proto: str,
    video_proto: str,
    video_direction: str,
) -> None:
    audio, video = mp._negotiate_media(
        _media_descriptions(
            audio_proto=audio_proto,
            video_proto=video_proto,
            video_direction=video_direction,
        ),
        _media_profile(),
    )

    assert audio.endpoint == ("192.0.2.10", 4000)
    assert audio.codec.casefold() == "pcma/8000"
    assert video.endpoint == ("192.0.2.10", 4002)
    assert video.codec.casefold() == "h264/90000"


@pytest.mark.parametrize("direction", ["sendonly", "recvonly", "inactive"])
def test_negotiate_media_requires_sendrecv_audio(direction: str) -> None:
    with pytest.raises(mp.MediaNegotiationError, match="incompatible direction"):
        mp._negotiate_media(
            _media_descriptions(audio_direction=direction),
            _media_profile(),
        )


@pytest.mark.parametrize("direction", ["recvonly", "inactive"])
def test_negotiate_media_rejects_video_we_cannot_receive(direction: str) -> None:
    with pytest.raises(mp.MediaNegotiationError, match="incompatible direction"):
        mp._negotiate_media(
            _media_descriptions(video_direction=direction),
            _media_profile(),
        )


def test_negotiate_media_rejects_session_level_crypto() -> None:
    answer = mp.ParsedSdp(
        crypto=[
            "1 AES_CM_128_HMAC_SHA1_32 "
            "inline:MDEyMzQ1Njc4OUFCQ0RFRg=="
        ],
        direction="sendrecv",
        medias=_media_descriptions(audio_direction="", video_direction=""),
    )

    with pytest.raises(mp.MediaNegotiationError, match="session-level crypto"):
        mp._negotiate_media(answer, _media_profile())


def test_negotiate_media_applies_sendrecv_session_direction() -> None:
    answer = mp.ParsedSdp(
        direction="sendrecv",
        medias=_media_descriptions(audio_direction="", video_direction=""),
    )

    audio, video = mp._negotiate_media(answer, _media_profile())

    assert audio.codec.casefold() == "pcma/8000"
    assert video.codec.casefold() == "h264/90000"


def test_media_direction_overrides_session_direction_per_leg() -> None:
    descriptions = _media_descriptions(
        audio_direction="sendrecv",
        video_direction="",
    )
    answer = mp.ParsedSdp(direction="sendonly", medias=descriptions)

    audio, video = mp._negotiate_media(answer, _media_profile())

    assert audio.endpoint == ("192.0.2.10", 4000)
    assert video.endpoint == ("192.0.2.10", 4002)


@pytest.mark.parametrize(
    ("session_direction", "audio_direction"),
    [("sendonly", ""), ("recvonly", "sendrecv"), ("inactive", "sendrecv")],
)
def test_negotiate_media_rejects_incompatible_inherited_direction(
    session_direction: str,
    audio_direction: str,
) -> None:
    answer = mp.ParsedSdp(
        direction=session_direction,
        medias=_media_descriptions(
            audio_direction=audio_direction,
            video_direction="",
        ),
    )

    with pytest.raises(mp.MediaNegotiationError, match="incompatible direction"):
        mp._negotiate_media(answer, _media_profile())


def test_rtp_protocol_filters_payload_type_before_decrypt_and_rewrite() -> None:
    decrypt_calls: list[bytes] = []
    forwarded: list[bytes] = []
    first_packets: list[bytes] = []

    def _decrypt(packet: bytes, _key: bytes) -> bytes:
        decrypt_calls.append(packet)
        return packet

    protocol = mp._RTPProtocol(
        forwarded.append,
        rewrite_pt=96,
        on_first_packet=first_packets.append,
        label="video",
        decrypt_key=b"0123456789ABCDEF",
        decryptor=_decrypt,
        accepted_payload_types={102},
    )
    unnegotiated = _rtp_packet(b"\x67\x42\x40\x1e", pt=103)
    negotiated = _rtp_packet(b"\x67\x42\x40\x1e", seq=2, pt=102)

    protocol.datagram_received(unnegotiated, ("192.0.2.2", 5000))

    assert decrypt_calls == []
    assert forwarded == []
    assert first_packets == []
    assert protocol.dropped_payload_types == {103: 1}
    assert protocol._rewrites == 0

    protocol.datagram_received(negotiated, ("192.0.2.2", 5000))

    assert decrypt_calls == [negotiated]
    assert len(forwarded) == 1
    assert first_packets == [negotiated]
    assert forwarded[0][1] & 0x7F == 96
    assert protocol._decrypts == 1
    assert protocol._rewrites == 1


def test_mrange_keeps_documented_102_to_96_wire_quirk_fail_closed() -> None:
    """MRANGE may advertise H.264 PT 102 while emitting only PT 96."""
    profile = gateway_profile.get_gateway_profile(
        gateway_profile.GATEWAY_KIND_MRANGE
    ).media_profile
    assert profile is not None
    _audio, negotiated_video = mp._negotiate_media(
        _media_descriptions(), profile
    )
    forwarded: list[bytes] = []
    protocol = mp._RTPProtocol(
        forwarded.append,
        rewrite_pt=negotiated_video.public_payload_type,
        on_first_packet=None,
        label="video",
        accepted_payload_types=profile.accepted_video_payload_types(
            negotiated_video.wire_payload_type
        ),
    )

    wire_quirk = _rtp_packet(b"\x67\x42\x40\x1e", pt=96)
    unrelated = _rtp_packet(b"\x67\x42\x40\x1e", seq=2, pt=97)
    protocol.datagram_received(wire_quirk, ("192.0.2.10", 4002))
    protocol.datagram_received(unrelated, ("192.0.2.10", 4002))

    assert forwarded == [wire_quirk]
    assert protocol.dropped_payload_types == {97: 1}


def test_m22401_forwards_observed_pt96_wire_alias_fail_closed() -> None:
    """M22401 may negotiate H.264 PT 102 while emitting PT 96 on wire."""
    profile = gateway_profile.get_gateway_profile(
        gateway_profile.GATEWAY_KIND_M22401
    ).media_profile
    assert profile is not None
    _audio, negotiated_video = mp._negotiate_media(
        _media_descriptions(), profile
    )
    assert negotiated_video.wire_payload_type == 102
    assert negotiated_video.public_payload_type == 96
    assert profile.accepted_video_payload_types(102) == frozenset({96, 102})

    forwarded: list[bytes] = []
    protocol = mp._RTPProtocol(
        forwarded.append,
        rewrite_pt=negotiated_video.public_payload_type,
        on_first_packet=None,
        label="video",
        accepted_payload_types=profile.accepted_video_payload_types(
            negotiated_video.wire_payload_type
        ),
    )

    wire_quirk = _rtp_packet(b"\x67\x42\x40\x1e", pt=96)
    unrelated = _rtp_packet(b"\x67\x42\x40\x1e", seq=2, pt=97)
    protocol.datagram_received(wire_quirk, ("192.0.2.10", 4002))
    protocol.datagram_received(unrelated, ("192.0.2.10", 4002))

    assert len(forwarded) == 1
    assert forwarded[0][1] & 0x7F == negotiated_video.public_payload_type
    assert mp._rtp_payload(forwarded[0]) == b"\x67\x42\x40\x1e"
    assert protocol.dropped_payload_types == {97: 1}


def test_rtp_protocol_filters_source_before_decrypt_and_callbacks() -> None:
    decrypt_calls: list[bytes] = []
    forwarded: list[bytes] = []
    first_packets: list[bytes] = []

    def _decrypt(packet: bytes, _key: bytes) -> bytes:
        decrypt_calls.append(packet)
        return packet

    protocol = mp._RTPProtocol(
        forwarded.append,
        rewrite_pt=96,
        on_first_packet=first_packets.append,
        label="video",
        decrypt_key=b"0123456789ABCDEF",
        decryptor=_decrypt,
        accepted_payload_types={102},
        expected_source=("192.0.2.2", 5000),
    )
    packet = _rtp_packet(b"\x67\x42\x40\x1e", pt=102)

    protocol.datagram_received(packet, ("192.0.2.3", 5000))
    protocol.datagram_received(packet, ("192.0.2.2", 5001))

    assert protocol.dropped_sources == 2
    assert protocol.payload_types == {}
    assert decrypt_calls == []
    assert first_packets == []
    assert forwarded == []

    protocol.datagram_received(packet, ("192.0.2.2", 5000))

    assert protocol.dropped_sources == 2
    assert protocol.payload_types == {102: 1}
    assert decrypt_calls == [packet]
    assert first_packets == [packet]
    assert len(forwarded) == 1
    assert forwarded[0][1] & 0x7F == 96


def test_rtp_protocol_drops_malformed_packet_before_decrypt() -> None:
    decrypt_calls: list[bytes] = []
    protocol = mp._RTPProtocol(
        lambda _packet: pytest.fail("malformed RTP must not be forwarded"),
        rewrite_pt=96,
        on_first_packet=None,
        decrypt_key=b"0123456789ABCDEF",
        decryptor=lambda packet, _key: decrypt_calls.append(packet) or packet,
        accepted_payload_types={102},
    )

    protocol.datagram_received(b"\x80\x66short", ("192.0.2.2", 5000))

    assert decrypt_calls == []
    assert protocol.invalid_rtp == 1


@pytest.mark.parametrize("use_stap_a", [False, True])
def test_video_gate_drops_pre_sps_and_opens_on_sps(use_stap_a: bool) -> None:
    sps = b"\x67\x42\x40\x1e"
    pps = b"\x68\xce\x30\xa4"
    opening_payload = sps
    if use_stap_a:
        opening_payload = (
            b"\x78"
            + len(sps).to_bytes(2, "big")
            + sps
            + len(pps).to_bytes(2, "big")
            + pps
        )
    forwarded: list[bytes] = []
    observed: list[tuple[bytes, bytes]] = []
    protocol = mp._RTPProtocol(
        forwarded.append,
        rewrite_pt=96,
        on_first_packet=None,
        label="video",
        accepted_payload_types={102},
        gate_until_sps=True,
        on_parameter_sets=lambda new_sps, new_pps: observed.append(
            (new_sps, new_pps)
        ),
    )

    protocol.datagram_received(
        _rtp_packet(b"\x65\x01\x02", pt=102), ("192.0.2.2", 5000)
    )
    assert forwarded == []
    assert protocol.pre_sps_dropped == 1
    assert protocol.gate_open is False

    protocol.datagram_received(
        _rtp_packet(opening_payload, seq=2, pt=102), ("192.0.2.2", 5000)
    )

    assert len(forwarded) == 1
    assert protocol.gate_open is True
    assert protocol.sps == sps
    assert protocol.pps == (pps if use_stap_a else None)
    assert observed == ([(sps, pps)] if use_stap_a else [])

    protocol.datagram_received(
        _rtp_packet(b"\x65\x03\x04", seq=3, pt=102),
        ("192.0.2.2", 5000),
    )
    assert len(forwarded) == 2


def test_video_gate_rejects_malformed_stap_a() -> None:
    protocol = mp._RTPProtocol(
        lambda _packet: pytest.fail("malformed STAP-A must not open the gate"),
        rewrite_pt=96,
        on_first_packet=None,
        label="video",
        accepted_payload_types={102},
        gate_until_sps=True,
    )

    protocol.datagram_received(
        _rtp_packet(b"\x78\x00\x10\x67\x42", pt=102),
        ("192.0.2.2", 5000),
    )

    assert protocol.gate_open is False
    assert protocol.pre_sps_dropped == 1


def test_rtcp_pli_and_fir_wire_bytes() -> None:
    reporter = 0x01020304
    media = 0x11223344

    assert mp._build_rtcp_pli(reporter, media) == bytes.fromhex(
        "81 ce 00 02 01 02 03 04 11 22 33 44"
    )
    assert mp._build_rtcp_fir(reporter, media, 0x7F) == bytes.fromhex(
        "84 ce 00 04 01 02 03 04 00 00 00 00 "
        "11 22 33 44 7f 00 00 00"
    )


class _FakeDatagramTransport:
    def __init__(self) -> None:
        self.sent: list[tuple[bytes, tuple[str, int]]] = []

    def sendto(self, data: bytes, dest: tuple[str, int]) -> None:
        self.sent.append((data, dest))


async def _exercise_on_demand_talkback() -> None:
    transport = _FakeDatagramTransport()
    sender = mp._PCMATalkSender(
        transport,
        ("192.0.2.1", 4000),
        samples_per_packet=80,
        packet_rate=100,
    )
    await sender.start()
    try:
        await asyncio.sleep(0.03)
        assert sender.active is True
        assert sender.talking is False
        assert sender.feed_pcm16le(b"\x00\x00" * 80) == 0
        assert transport.sent == []
        assert sender.stats()["silence_packets"] == 0

        sender.start_talk()
        assert sender.feed_pcm16le(b"\x00\x00" * 80) == 1
        await asyncio.sleep(0.03)
        assert transport.sent
        first_packet = transport.sent[0][0]
        assert first_packet[1] & 0x7F == 8
        assert mp._rtp_payload(first_packet) == b"\xd5" * 80
        assert sender.stats()["voice_packets"] >= 1

        sender.stop_talk()
        sent_after_stop = len(transport.sent)
        await asyncio.sleep(0.03)
        assert len(transport.sent) == sent_after_stop
    finally:
        await sender.stop()


def test_talkback_sends_zero_idle_rtp() -> None:
    asyncio.run(_exercise_on_demand_talkback())


@pytest.mark.parametrize(
    ("samples_per_packet", "packets_per_second"),
    [(80, 100), (160, 50)],
)
def test_talkback_uses_profile_cadence(
    samples_per_packet: int,
    packets_per_second: int,
) -> None:
    profile = _media_profile(
        samples_per_packet=samples_per_packet,
        packets_per_second=packets_per_second,
    )
    transport = _FakeDatagramTransport()
    sender = mp._PCMATalkSender(
        transport,
        ("192.0.2.1", 4000),
        samples_per_packet=profile.samples_per_packet,
        packet_rate=profile.packets_per_second,
    )
    sender.seq = 7
    sender.timestamp = 9000
    payload = b"\xd5" * profile.samples_per_packet

    sender._send_pcma(payload, marker=True)

    packet, dest = transport.sent[0]
    assert dest == ("192.0.2.1", 4000)
    assert sender.interval == pytest.approx(1 / packets_per_second)
    assert sender._silence_payload == payload
    assert struct.unpack_from("!H", packet, 2)[0] == 7
    assert struct.unpack_from("!I", packet, 4)[0] == 9000
    assert mp._rtp_payload(packet) == payload
    assert sender.seq == 8
    assert sender.timestamp == 9000 + samples_per_packet


def test_talkback_wraps_aes_without_counting_envelope_in_timestamp() -> None:
    key = b"0123456789ABCDEF"
    profile = _media_profile()
    transport = _FakeDatagramTransport()
    sender = mp._PCMATalkSender(
        transport,
        ("192.0.2.1", 4000),
        samples_per_packet=profile.samples_per_packet,
        packet_rate=profile.packets_per_second,
        encrypt_key=key,
    )
    sender.seq = 7
    sender.timestamp = 9000
    clear = b"\xd5" * profile.samples_per_packet

    sender._send_pcma(clear, marker=True)

    packet, _dest = transport.sent[0]
    assert packet[1] == 0x80 | 8
    assert mp._rtp_payload(packet) == _aes_envelope(clear, key)
    decrypted = mp._decrypt_abb_audio_rtp(
        packet,
        key,
        expected_samples=profile.samples_per_packet,
    )
    assert decrypted is not None
    assert mp._rtp_payload(decrypted) == clear
    assert sender.timestamp == 9080
    assert sender.stats()["samples_per_packet"] == 80
    assert sender.stats()["aes_wrapped"] is True


async def _exercise_cancelled_stream_open() -> None:
    class _CancelledDialer:
        def __init__(self) -> None:
            self.dial_calls: list[tuple[mp.Door, int, int]] = []
            self.hangup_calls = 0

        async def dial(
            self,
            door: mp.Door,
            *,
            audio_port: int,
            video_port: int,
        ) -> None:
            self.dial_calls.append((door, audio_port, video_port))
            raise asyncio.CancelledError

        async def hangup(self, *, call_id: str) -> None:
            del call_id
            self.hangup_calls += 1

    allocated: list[socket.socket] = []

    def _allocate(bind_ip: str) -> socket.socket:
        media_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        media_socket.bind((bind_ip, 0))
        media_socket.setblocking(False)
        allocated.append(media_socket)
        return media_socket

    dialer = _CancelledDialer()
    session = mp.StreamSession(
        dialer=dialer,
        door=mp.Door("Front door", "sip:front@example.test", "front"),
        gateway_host="192.0.2.1",
        media_profile=_media_profile(),
    )

    with (
        patch.object(mp, "best_local_ip_for", return_value="127.0.0.1"),
        patch.object(mp, "_alloc_udp", side_effect=_allocate),
        pytest.raises(asyncio.CancelledError),
    ):
        await session.open()

    assert len(dialer.dial_calls) == 1
    assert dialer.hangup_calls == 0
    assert len(allocated) == 2
    assert all(media_socket.fileno() == -1 for media_socket in allocated)
    assert session.active is False
    assert session.talkback_ready is False
    assert session._call is None
    assert session._video_sock is None
    assert session._audio_sock is None
    assert session._video_transport is None
    assert session._audio_transport is None
    assert session._video_proto is None
    assert session._audio_proto is None
    assert session._talk_sender is None
    assert session._keepalive_task is None
    assert session._rtcp_task is None
    assert session._stats_task is None
    assert session._keyframe_task is None
    assert session._endpoints.audio is None
    assert session._endpoints.video is None
    assert session._stop.is_set()


def test_stream_open_cancellation_rolls_back_and_propagates() -> None:
    asyncio.run(_exercise_cancelled_stream_open())

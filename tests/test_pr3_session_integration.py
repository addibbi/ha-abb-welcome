"""Offline integration contracts for the PR3 SIP/media session boundary."""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import sys
import types
from dataclasses import dataclass
from pathlib import Path

import pytest
from conftest import PACKAGE_ROOT, install_stubs, load_modules

_modules = load_modules(
    "gateway_profile",
    "gateway_runtime",
    "intercom_dialer",
    "media_crypto",
    "media_pipeline",
    "sip_listener",
)
gateway_profile = _modules["gateway_profile"]
gateway_runtime = _modules["gateway_runtime"]
intercom_dialer = _modules["intercom_dialer"]
media_crypto = _modules["media_crypto"]
media_pipeline = _modules["media_pipeline"]
sip_listener = _modules["sip_listener"]


def _offer_text(*media_lines: str) -> str:
    return "\r\n".join(
        [
            "v=0",
            "o=station 1 1 IN IP4 192.0.2.20",
            "s=Talk",
            "c=IN IP4 192.0.2.20",
            "t=0 0",
            *media_lines,
            "",
        ]
    )


def _offer(*media_lines: str) -> object:
    return intercom_dialer.parse_sdp(_offer_text(*media_lines))


def test_incoming_answer_selects_only_pcma_h264_and_reflects_crypto() -> None:
    audio_key = base64.b64encode(b"audio-key-16byte").decode("ascii")
    video_key = base64.b64encode(b"video-key-16byte").decode("ascii")
    offer = _offer(
        "m=audio 41000 RTP/AVP 111 8 0",
        "a=rtpmap:111 opus/48000/2",
        "a=rtpmap:8 PCMA/8000",
        "a=rtpmap:0 PCMU/8000",
        f"a=crypto:1 AES_CM_128_HMAC_SHA1_32 inline:{audio_key}",
        "m=video 42000 RTP/AVP 100 102",
        "a=rtpmap:100 VP8/90000",
        "a=rtpmap:102 H264/90000",
        "a=fmtp:102 packetization-mode=1;profile-level-id=42401e",
        f"a=crypto:2 AES_CM_128_HMAC_SHA1_32 inline:{video_key}",
    )

    answer_text = sip_listener._build_answer_sdp(
        offer,
        username="ha-client",
        media_ip="192.0.2.10",
        audio_port=51000,
        video_port=52000,
    )
    answer = intercom_dialer.parse_sdp(answer_text)

    assert len(answer.medias) == 2
    audio, video = answer.medias
    assert (audio.media, audio.port, audio.payload_types) == (
        "audio",
        51000,
        [8],
    )
    assert audio.rtpmap == {8: "PCMA/8000"}
    assert audio.crypto == [
        f"1 AES_CM_128_HMAC_SHA1_32 inline:{audio_key}"
    ]
    assert (video.media, video.port, video.payload_types) == (
        "video",
        52000,
        [102],
    )
    assert video.rtpmap == {102: "H264/90000"}
    assert video.fmtp == {
        102: "packetization-mode=1;profile-level-id=42401e"
    }
    assert video.crypto == [
        f"2 AES_CM_128_HMAC_SHA1_32 inline:{video_key}"
    ]
    assert "opus/" not in answer_text
    assert "PCMU/" not in answer_text
    assert "VP8/" not in answer_text


@pytest.mark.parametrize(
    "media_lines",
    [
        (
            "m=audio 41000 RTP/AVP 111",
            "a=rtpmap:111 opus/48000/2",
            "m=video 42000 RTP/AVP 102",
            "a=rtpmap:102 H264/90000",
        ),
        (
            "m=audio 41000 RTP/AVP 8",
            "a=rtpmap:8 PCMA/8000",
            "m=video 42000 RTP/AVP 100",
            "a=rtpmap:100 VP8/90000",
        ),
    ],
    ids=("no-pcma", "no-h264"),
)
def test_incoming_answer_rejects_offer_without_required_codec(
    media_lines: tuple[str, ...],
) -> None:
    with pytest.raises(ValueError):
        sip_listener._build_answer_sdp(
            _offer(*media_lines),
            username="ha-client",
            media_ip="192.0.2.10",
            audio_port=51000,
            video_port=52000,
        )


@pytest.mark.parametrize(
    "crypto_attribute",
    [
        "1 AES_CM_128_HMAC_SHA1_32 inline:not-base64!",
        "1 AES_CM_128_HMAC_SHA1_80 inline:YWJjZA==",
        "1 AES_CM_128_HMAC_SHA1_32 inline:YWJjZA==|2^20",
    ],
    ids=("bad-base64", "unsupported-suite", "key-lifetime"),
)
def test_incoming_answer_rejects_malformed_crypto(
    crypto_attribute: str,
) -> None:
    offer = _offer(
        "m=audio 41000 RTP/AVP 8",
        "a=rtpmap:8 PCMA/8000",
        f"a=crypto:{crypto_attribute}",
        "m=video 42000 RTP/AVP 102",
        "a=rtpmap:102 H264/90000",
    )

    with pytest.raises(media_crypto.MediaCryptoError):
        sip_listener._build_answer_sdp(
            offer,
            username="ha-client",
            media_ip="192.0.2.10",
            audio_port=51000,
            video_port=52000,
        )


def test_crypto_comes_from_the_same_selected_second_media_lines() -> None:
    audio_key = base64.b64encode(b"selected-audio!!").decode("ascii")
    video_key = base64.b64encode(b"selected-video!!").decode("ascii")
    offer = _offer(
        "m=audio 0 RTP/AVP 8",
        "a=rtpmap:8 PCMA/8000",
        "a=crypto:1 AES_CM_128_HMAC_SHA1_32 inline:invalid!",
        "m=audio 41000 RTP/AVPF 8",
        "a=rtpmap:8 PCMA/8000",
        f"a=crypto:2 AES_CM_128_HMAC_SHA1_32 inline:{audio_key}",
        "m=video 0 RTP/AVP 100",
        "a=rtpmap:100 VP8/90000",
        "a=crypto:3 AES_CM_128_HMAC_SHA1_32 inline:invalid!",
        "m=video 42000 RTP/AVP 102",
        "a=rtpmap:102 H264/90000",
        f"a=crypto:4 AES_CM_128_HMAC_SHA1_32 inline:{video_key}",
    )

    answer = intercom_dialer.parse_sdp(
        sip_listener._build_answer_sdp(
            offer,
            username="ha-client",
            media_ip="192.0.2.10",
            audio_port=51000,
            video_port=52000,
        )
    )

    assert len(answer.medias) == 2
    assert answer.medias[0].crypto == [
        f"2 AES_CM_128_HMAC_SHA1_32 inline:{audio_key}"
    ]
    assert answer.medias[1].crypto == [
        f"4 AES_CM_128_HMAC_SHA1_32 inline:{video_key}"
    ]


@pytest.mark.parametrize(
    "duplicate_lines",
    [
        (
            "m=audio 41100 RTP/AVP 8",
            "a=rtpmap:8 PCMA/8000",
        ),
        (
            "m=video 42100 RTP/AVP 103",
            "a=rtpmap:103 H264/90000",
        ),
        (
            "m=audio 41100 RTP/AVP 111",
            "a=rtpmap:111 opus/48000/2",
        ),
        (
            "m=video 42100 RTP/AVP 100",
            "a=rtpmap:100 VP8/90000",
        ),
    ],
    ids=(
        "multiple-audio-supported",
        "multiple-video-supported",
        "multiple-audio-one-incompatible",
        "multiple-video-one-incompatible",
    ),
)
def test_multiple_active_media_lines_are_ambiguous_before_codec_selection(
    duplicate_lines: tuple[str, ...],
) -> None:
    offer = _offer(
        "m=audio 41000 RTP/AVP 8",
        "a=rtpmap:8 PCMA/8000",
        "m=video 42000 RTP/AVP 102",
        "a=rtpmap:102 H264/90000",
        *duplicate_lines,
    )

    with pytest.raises(ValueError, match="ambiguous"):
        sip_listener._build_answer_sdp(
            offer,
            username="ha-client",
            media_ip="192.0.2.10",
            audio_port=51000,
            video_port=52000,
        )


@pytest.mark.parametrize(
    ("media", "protocol"),
    [
        ("audio", "RTP/SAVP"),
        ("video", "UDP/TLS/RTP/SAVPF"),
        ("video", "RTP/AVP/TCP"),
    ],
)
def test_incoming_answer_rejects_unsupported_rtp_protocol(
    media: str,
    protocol: str,
) -> None:
    audio_protocol = protocol if media == "audio" else "RTP/AVP"
    video_protocol = protocol if media == "video" else "RTP/AVPF"
    offer = _offer(
        f"m=audio 41000 {audio_protocol} 8",
        "a=rtpmap:8 PCMA/8000",
        f"m=video 42000 {video_protocol} 102",
        "a=rtpmap:102 H264/90000",
    )

    with pytest.raises(ValueError, match="unsupported protocol"):
        sip_listener._build_answer_sdp(
            offer,
            username="ha-client",
            media_ip="192.0.2.10",
            audio_port=51000,
            video_port=52000,
        )


@pytest.mark.parametrize(
    ("media", "direction"),
    [
        ("audio", "sendonly"),
        ("audio", "recvonly"),
        ("video", "inactive"),
        ("video", "recvonly"),
    ],
)
def test_incoming_answer_rejects_incompatible_media_direction(
    media: str,
    direction: str,
) -> None:
    offer = _offer(
        "m=audio 41000 RTP/AVP 8",
        "a=rtpmap:8 PCMA/8000",
        *(f"a={direction}",) if media == "audio" else (),
        "m=video 42000 RTP/AVPF 102",
        "a=rtpmap:102 H264/90000",
        *(f"a={direction}",) if media == "video" else (),
    )

    with pytest.raises(ValueError, match="incompatible direction"):
        sip_listener._build_answer_sdp(
            offer,
            username="ha-client",
            media_ip="192.0.2.10",
            audio_port=51000,
            video_port=52000,
        )


def test_incoming_sendonly_video_is_answered_recvonly() -> None:
    answer = intercom_dialer.parse_sdp(
        sip_listener._build_answer_sdp(
            _offer(
                "m=audio 41000 RTP/AVP 8",
                "a=rtpmap:8 PCMA/8000",
                "a=sendrecv",
                "m=video 42000 RTP/AVPF 102",
                "a=rtpmap:102 H264/90000",
                "a=sendonly",
            ),
            username="ha-client",
            media_ip="192.0.2.10",
            audio_port=51000,
            video_port=52000,
        )
    )

    assert answer.medias[0].direction == "sendrecv"
    assert answer.medias[1].direction == "recvonly"


def test_incoming_answer_selects_codecs_declared_by_media_profile() -> None:
    profile = gateway_profile.MediaProfile(
        key="alternate-codecs",
        audio_clock_rate=8000,
        samples_per_packet=160,
        packets_per_second=50,
        audio_codec="G722/8000",
        video_codec="VP8/90000",
    )
    answer_text = sip_listener._build_answer_sdp(
        _offer(
            "m=audio 41000 RTP/AVP 8 9",
            "a=rtpmap:8 PCMA/8000",
            "a=rtpmap:9 G722/8000",
            "m=video 42000 RTP/AVPF 102 100",
            "a=rtpmap:102 H264/90000",
            "a=rtpmap:100 VP8/90000",
        ),
        username="ha-client",
        media_ip="192.0.2.10",
        audio_port=51000,
        video_port=52000,
        media_profile=profile,
    )
    answer = intercom_dialer.parse_sdp(answer_text)

    assert answer.medias[0].payload_types == [9]
    assert answer.medias[0].rtpmap == {9: "G722/8000"}
    assert answer.medias[1].payload_types == [100]
    assert answer.medias[1].rtpmap == {100: "VP8/90000"}
    assert "PCMA/8000" not in answer_text
    assert "H264/90000" not in answer_text


def test_parse_sdp_preserves_session_level_direction_and_crypto() -> None:
    session_key = base64.b64encode(b"session-key-16!!").decode("ascii")
    media_key = base64.b64encode(b"media-key-16!!!!").decode("ascii")
    parsed = intercom_dialer.parse_sdp(
        _offer_text(
            "a=sendonly",
            f"a=crypto:1 AES_CM_128_HMAC_SHA1_32 inline:{session_key}",
            "m=audio 41000 RTP/AVP 8",
            "a=rtpmap:8 PCMA/8000",
            "a=sendrecv",
            f"a=crypto:2 AES_CM_128_HMAC_SHA1_32 inline:{media_key}",
            "m=video 42000 RTP/AVP 102",
            "a=rtpmap:102 H264/90000",
        )
    )

    assert parsed.direction == "sendonly"
    assert parsed.crypto == [
        f"1 AES_CM_128_HMAC_SHA1_32 inline:{session_key}"
    ]
    assert parsed.medias[0].direction == "sendrecv"
    assert parsed.medias[0].crypto == [
        f"2 AES_CM_128_HMAC_SHA1_32 inline:{media_key}"
    ]
    assert parsed.medias[1].direction == ""
    assert parsed.medias[1].crypto == []


def test_incoming_answer_rejects_session_level_crypto() -> None:
    session_key = base64.b64encode(b"session-key-16!!").decode("ascii")
    offer = _offer(
        f"a=crypto:1 AES_CM_128_HMAC_SHA1_32 inline:{session_key}",
        "m=audio 41000 RTP/AVP 8",
        "a=rtpmap:8 PCMA/8000",
        "m=video 42000 RTP/AVP 102",
        "a=rtpmap:102 H264/90000",
    )

    with pytest.raises(ValueError, match="session-level crypto"):
        sip_listener._build_answer_sdp(
            offer,
            username="ha-client",
            media_ip="192.0.2.10",
            audio_port=51000,
            video_port=52000,
        )


@pytest.mark.parametrize(
    ("session_direction", "audio_override", "video_override"),
    [
        ("recvonly", "", "sendrecv"),
        ("inactive", "sendrecv", ""),
        ("sendonly", "", ""),
    ],
    ids=(
        "audio-inherits-recvonly",
        "video-inherits-inactive",
        "session-sendonly-does-not-satisfy-audio",
    ),
)
def test_session_level_direction_is_applied_to_each_media_leg(
    session_direction: str,
    audio_override: str,
    video_override: str,
) -> None:
    audio_direction = (f"a={audio_override}",) if audio_override else ()
    video_direction = (f"a={video_override}",) if video_override else ()
    offer = _offer(
        f"a={session_direction}",
        "m=audio 41000 RTP/AVP 8",
        "a=rtpmap:8 PCMA/8000",
        *audio_direction,
        "m=video 42000 RTP/AVP 102",
        "a=rtpmap:102 H264/90000",
        *video_direction,
    )

    with pytest.raises(ValueError, match="incompatible direction"):
        sip_listener._build_answer_sdp(
            offer,
            username="ha-client",
            media_ip="192.0.2.10",
            audio_port=51000,
            video_port=52000,
        )


@pytest.mark.parametrize(
    ("gateway_kind", "expected_ptime"),
    [
        (None, "20"),
        (gateway_profile.GATEWAY_KIND_MRANGE, "20"),
        (gateway_profile.GATEWAY_KIND_M22401, "10"),
    ],
    ids=("default", "mrange", "m22401"),
)
def test_incoming_answer_packet_time_follows_media_profile(
    gateway_kind: str | None,
    expected_ptime: str,
) -> None:
    profile = (
        gateway_profile.get_gateway_profile(gateway_kind).media_profile
        if gateway_kind is not None
        else None
    )
    answer = sip_listener._build_answer_sdp(
        _offer(
            "m=audio 41000 RTP/AVPF 8",
            "a=rtpmap:8 PCMA/8000",
            "m=video 42000 RTP/AVP 102",
            "a=rtpmap:102 H264/90000",
        ),
        username="ha-client",
        media_ip="192.0.2.10",
        audio_port=51000,
        video_port=52000,
        media_profile=profile,
    )

    assert answer.count("a=ptime:") == 1
    assert f"a=ptime:{expected_ptime}\r\n" in answer


class _SipWriter:
    def __init__(self) -> None:
        self.data = bytearray()

    def is_closing(self) -> bool:
        return False

    def write(self, data: bytes) -> None:
        self.data.extend(data)

    async def drain(self) -> None:
        return None


def _pending_invite(body: str, *, call_id: str) -> object:
    frame = sip_listener._SipFrame(
        start_line="INVITE sip:ha@example.test SIP/2.0",
        headers=[
            ("Via", "SIP/2.0/TLS panel.example.test;branch=z9hG4bK-ring"),
            ("From", "<sip:door-1@example.test>;tag=remote"),
            ("To", "<sip:ha@example.test>"),
            ("Call-ID", call_id),
            ("CSeq", "1 INVITE"),
            ("Contact", "<sip:door-1@192.0.2.20:5061;transport=tls>"),
            ("Content-Type", "application/sdp"),
            ("Content-Length", str(len(body.encode("utf-8")))),
        ],
        body=body.encode("utf-8"),
        raw=b"offline-invite",
    )
    frame._received_at = sip_listener.time.time()
    return frame


def test_listener_passes_its_media_profile_to_incoming_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _exercise() -> None:
        profile = gateway_profile.get_gateway_profile(
            gateway_profile.GATEWAY_KIND_M22401
        ).media_profile
        assert profile is not None
        listener = sip_listener.SipListener(
            host="192.0.2.1",
            username="ha",
            password="secret",
            domain="example.test",
            media_profile=profile,
        )
        writer = _SipWriter()
        listener._writer = writer
        listener._local_ip = "192.0.2.10"
        listener._local_port = 5061
        call_id = "profile-aware-call"
        listener._open_invites[call_id] = _pending_invite(
            _offer_text(
                "m=audio 41000 RTP/AVP 8",
                "a=rtpmap:8 PCMA/8000",
                "m=video 42000 RTP/AVP 102",
                "a=rtpmap:102 H264/90000",
            ),
            call_id=call_id,
        )

        captured_profiles: list[object] = []
        original_build_answer = sip_listener._build_answer_sdp

        def _capture_profile(*args: object, **kwargs: object) -> str:
            captured_profiles.append(kwargs.get("media_profile"))
            return original_build_answer(*args, **kwargs)

        monkeypatch.setattr(sip_listener, "_build_answer_sdp", _capture_profile)
        response_codes: list[int] = []

        async def _respond(
            _writer: object,
            frame: object,
            code: int,
            _reason: str,
            **_kwargs: object,
        ) -> None:
            response_codes.append(code)
            if code == 200:
                response_call_id = sip_listener._header(frame.headers, "Call-ID")
                dialog = listener._accepted_dialogs[response_call_id]
                dialog.ack_received = True
                dialog.ack_event.set()

        listener._respond = _respond
        accepted = await listener.accept_pending_call(
            station_id="door-1",
            media_ip="192.0.2.10",
            audio_port=51000,
            video_port=52000,
        )

        assert listener.media_profile is profile
        assert captured_profiles == [profile]
        assert response_codes == [200]
        assert accepted is not None
        assert accepted.ack_received is True
        listener._finish_accepted_dialog(call_id, "test_cleanup")

    asyncio.run(_exercise())


@pytest.mark.parametrize(
    "media_lines",
    [
        (
            "m=audio 41000 RTP/AVP 111",
            "a=rtpmap:111 opus/48000/2",
            "m=video 42000 RTP/AVP 100",
            "a=rtpmap:100 VP8/90000",
        ),
        (
            "m=audio 41000 RTP/AVP 8",
            "a=rtpmap:8 PCMA/8000",
            "a=crypto:1 AES_CM_128_HMAC_SHA1_32 inline:not-base64!",
            "m=video 42000 RTP/AVP 102",
            "a=rtpmap:102 H264/90000",
        ),
    ],
    ids=("unsupported-codecs", "invalid-crypto"),
)
def test_accept_pending_call_rejects_invalid_media_without_dialog(
    media_lines: tuple[str, ...],
) -> None:
    async def _exercise() -> None:
        ended: list[tuple[str, str]] = []
        listener = sip_listener.SipListener(
            host="192.0.2.1",
            username="ha",
            password="secret",
            domain="example.test",
            on_call_ended=lambda call_id, reason: ended.append((call_id, reason)),
        )
        writer = _SipWriter()
        listener._writer = writer
        listener._local_ip = "192.0.2.10"
        listener._local_port = 5061
        call_id = "invalid-media-call"
        listener._open_invites[call_id] = _pending_invite(
            _offer_text(*media_lines),
            call_id=call_id,
        )

        with pytest.raises(ValueError):
            await listener.accept_pending_call(
                station_id="door-1",
                media_ip="192.0.2.10",
                audio_port=51000,
                video_port=52000,
            )

        assert bytes(writer.data).startswith(
            b"SIP/2.0 488 Not Acceptable Here\r\n"
        )
        assert b"SIP/2.0 200 OK" not in writer.data
        assert listener._open_invites == {}
        assert listener._accepted_dialogs == {}
        assert ended == [(call_id, "unsupported_media")]

    asyncio.run(_exercise())


class _BoundSocket:
    def __init__(self, port: int) -> None:
        self.port = port
        self.close_calls = 0

    def getsockname(self) -> tuple[str, int]:
        return ("127.0.0.1", self.port)

    def close(self) -> None:
        self.close_calls += 1


class _RejectingIncomingListener:
    def __init__(self) -> None:
        self.accept_calls: list[dict[str, object]] = []

    def pending_call_for_station(self, station_id: str) -> bool:
        return station_id == "door-1"

    async def accept_pending_call(self, **kwargs: object) -> object:
        self.accept_calls.append(kwargs)
        raise ValueError("invalid incoming media offer")


class _NoFallbackDialer:
    host = "192.0.2.1"

    def __init__(self) -> None:
        self.dial_calls = 0
        self.hangup_calls = 0

    async def dial(self, *_args: object, **_kwargs: object) -> object:
        self.dial_calls += 1
        raise AssertionError("outbound fallback must not be attempted")

    async def hangup(self, *_args: object, **_kwargs: object) -> None:
        self.hangup_calls += 1


def test_pending_invite_accept_failure_never_dials_and_cleans_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _exercise() -> None:
        sockets = [_BoundSocket(51000), _BoundSocket(52000)]
        allocated = iter(sockets)
        monkeypatch.setattr(
            media_pipeline,
            "best_local_ip_for",
            lambda _host: "127.0.0.1",
        )
        monkeypatch.setattr(
            media_pipeline,
            "_alloc_udp",
            lambda _bind_ip: next(allocated),
        )
        listener = _RejectingIncomingListener()
        dialer = _NoFallbackDialer()
        profile = gateway_profile.MediaProfile(
            key="m22401-session-test",
            audio_clock_rate=8000,
            samples_per_packet=80,
            packets_per_second=100,
        )
        session = media_pipeline.StreamSession(
            dialer=dialer,
            door=intercom_dialer.Door(
                "Front door",
                "sip:door-1@example.test",
                "door-1",
            ),
            gateway_host=dialer.host,
            incoming_listener=listener,
            pickup_allowed=lambda: True,
            media_profile=profile,
        )

        with pytest.raises(RuntimeError, match="could not be accepted"):
            await session.open()
        await session.close()

        assert listener.accept_calls == [
            {
                "station_id": "door-1",
                "media_ip": "127.0.0.1",
                "audio_port": 52000,
                "video_port": 51000,
            }
        ]
        assert dialer.dial_calls == 0
        assert dialer.hangup_calls == 0
        assert [sock.close_calls for sock in sockets] == [1, 1]
        assert session.active is False
        assert session._call is None
        assert session._video_sock is None
        assert session._audio_sock is None
        assert session._video_transport is None
        assert session._audio_transport is None
        assert session._accepted_incoming_call_id is None

    asyncio.run(_exercise())


def test_ack_timeout_sends_bye_cleans_up_and_never_dials_outbound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _exercise() -> None:
        sockets = [_BoundSocket(51000), _BoundSocket(52000)]
        allocated = iter(sockets)
        monkeypatch.setattr(
            media_pipeline,
            "best_local_ip_for",
            lambda _host: "127.0.0.1",
        )
        monkeypatch.setattr(
            media_pipeline,
            "_alloc_udp",
            lambda _bind_ip: next(allocated),
        )

        async def _ack_timeout(awaitable: object, timeout: float) -> object:
            assert timeout == 3.0
            close = getattr(awaitable, "close", None)
            if callable(close):
                close()
            raise asyncio.TimeoutError

        monkeypatch.setattr(sip_listener.asyncio, "wait_for", _ack_timeout)

        profile = gateway_profile.get_gateway_profile(
            gateway_profile.GATEWAY_KIND_M22401
        ).media_profile
        assert profile is not None
        ended: list[tuple[str, str]] = []
        listener = sip_listener.SipListener(
            host="192.0.2.1",
            username="ha",
            password="secret",
            domain="example.test",
            media_profile=profile,
            on_call_ended=lambda call_id, reason: ended.append((call_id, reason)),
        )
        writer = _SipWriter()
        listener._writer = writer
        listener._local_ip = "192.0.2.10"
        listener._local_port = 5061
        call_id = "ack-timeout-call"
        listener._open_invites[call_id] = _pending_invite(
            _offer_text(
                "m=audio 41000 RTP/AVP 8",
                "a=rtpmap:8 PCMA/8000",
                "m=video 42000 RTP/AVP 102",
                "a=rtpmap:102 H264/90000",
                "a=sendonly",
            ),
            call_id=call_id,
        )
        dialer = _NoFallbackDialer()
        session = media_pipeline.StreamSession(
            dialer=dialer,
            door=intercom_dialer.Door(
                "Front door",
                "sip:door-1@example.test",
                "door-1",
            ),
            gateway_host=dialer.host,
            incoming_listener=listener,
            pickup_allowed=lambda: True,
            media_profile=profile,
        )

        with pytest.raises(RuntimeError, match="could not be accepted"):
            await session.open()
        await session.close()

        wire = bytes(writer.data)
        assert wire.startswith(b"SIP/2.0 200 OK\r\n")
        assert wire.count(b"BYE sip:door-1@192.0.2.20:5061;transport=tls ") == 1
        assert listener._open_invites == {}
        assert listener._accepted_dialogs == {}
        assert listener._ended_dialog_reasons[call_id] == "local_bye"
        assert ended == [(call_id, "local_bye")]
        assert dialer.dial_calls == 0
        assert dialer.hangup_calls == 0
        assert [sock.close_calls for sock in sockets] == [1, 1]
        assert session.active is False
        assert session._video_sock is None
        assert session._audio_sock is None
        assert session._accepted_incoming_call_id is None

    asyncio.run(_exercise())


def test_cancelled_response_drain_closes_transport_without_outbound_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _exercise() -> None:
        sockets = [_BoundSocket(51000), _BoundSocket(52000)]
        allocated = iter(sockets)
        monkeypatch.setattr(
            media_pipeline,
            "best_local_ip_for",
            lambda _host: "127.0.0.1",
        )
        monkeypatch.setattr(
            media_pipeline,
            "_alloc_udp",
            lambda _bind_ip: next(allocated),
        )

        class _CancelledDrainWriter(_SipWriter):
            def __init__(self) -> None:
                super().__init__()
                self.close_calls = 0

            def is_closing(self) -> bool:
                return self.close_calls > 0

            async def drain(self) -> None:
                raise asyncio.CancelledError

            def close(self) -> None:
                self.close_calls += 1

        profile = gateway_profile.get_gateway_profile(
            gateway_profile.GATEWAY_KIND_M22401
        ).media_profile
        assert profile is not None
        ended: list[tuple[str, str]] = []
        listener = sip_listener.SipListener(
            host="192.0.2.1",
            username="ha",
            password="secret",
            domain="example.test",
            media_profile=profile,
            on_call_ended=lambda call_id, reason: ended.append((call_id, reason)),
        )
        writer = _CancelledDrainWriter()
        listener._writer = writer
        listener._local_ip = "192.0.2.10"
        listener._local_port = 5061
        call_id = "cancelled-response-call"
        listener._open_invites[call_id] = _pending_invite(
            _offer_text(
                "m=audio 41000 RTP/AVP 8",
                "a=rtpmap:8 PCMA/8000",
                "m=video 42000 RTP/AVP 102",
                "a=rtpmap:102 H264/90000",
                "a=sendonly",
            ),
            call_id=call_id,
        )
        dialer = _NoFallbackDialer()
        session = media_pipeline.StreamSession(
            dialer=dialer,
            door=intercom_dialer.Door(
                "Front door",
                "sip:door-1@example.test",
                "door-1",
            ),
            gateway_host=dialer.host,
            incoming_listener=listener,
            pickup_allowed=lambda: True,
            media_profile=profile,
        )

        with pytest.raises(asyncio.CancelledError):
            await session.open()

        assert bytes(writer.data).startswith(b"SIP/2.0 200 OK\r\n")
        assert b"BYE " not in writer.data
        assert writer.close_calls == 1
        assert listener._open_invites == {}
        assert listener._accepted_dialogs == {}
        assert listener._ended_dialog_reasons[call_id] == "answer_cancelled"
        assert ended == [(call_id, "answer_cancelled")]
        assert dialer.dial_calls == 0
        assert dialer.hangup_calls == 0
        assert [sock.close_calls for sock in sockets] == [1, 1]
        assert session.active is False
        assert session._video_sock is None
        assert session._audio_sock is None
        assert session._accepted_incoming_call_id is None

    asyncio.run(_exercise())


class _FakeStreamSession:
    """Minimal media session used to exercise coordinator ownership only."""

    def __init__(self, **kwargs: object) -> None:
        self.kwargs = kwargs
        self.active = False
        self.video_codec = "H264/90000"
        self.video_fmtp = None
        self.talkback_ready = True
        self.handlers: tuple[object | None, object | None] = (None, None)
        self.close_calls = 0
        self.start_calls = 0
        self.stop_calls = 0
        self.feed_calls: list[bytes] = []

    def set_packet_handlers(
        self,
        on_video: object | None,
        on_audio: object | None,
    ) -> None:
        self.handlers = (on_video, on_audio)

    async def open(self) -> None:
        self.active = True

    async def close(self) -> None:
        self.close_calls += 1
        self.active = False

    def talkback_stats(self) -> dict[str, object]:
        return {"active": self.talkback_ready, "talking": self.start_calls > self.stop_calls}

    def start_talkback(self) -> dict[str, object]:
        self.start_calls += 1
        return self.talkback_stats()

    def stop_talkback(self) -> dict[str, object]:
        self.stop_calls += 1
        return self.talkback_stats()

    def feed_talkback_pcm16le(self, pcm: bytes) -> dict[str, object]:
        self.feed_calls.append(pcm)
        return {"queued_frames_now": 1}


@dataclass
class _FakeDoor:
    name: str
    address: str
    station_id: str = ""


class _FakeDialer:
    host = "192.0.2.1"


class _FakeRtspSession:
    def __init__(self, session_id: str = "rtsp-1") -> None:
        self.session_id = session_id
        self.packets: list[tuple[int, bytes]] = []
        self.close_calls = 0

    def push_rtp(self, channel: int, packet: bytes) -> bool:
        self.packets.append((channel, packet))
        return True

    def push_video_rtp(self, packet: bytes) -> bool:
        return self.push_rtp(0, packet)

    def push_audio_rtp(self, packet: bytes) -> bool:
        return self.push_rtp(2, packet)

    def close(self) -> None:
        self.close_calls += 1


class _FakeHass:
    def async_create_background_task(
        self,
        coro: object,
        *,
        name: str,
    ) -> asyncio.Task:
        return asyncio.create_task(coro, name=name)


def _module(name: str, **attrs: object) -> types.ModuleType:
    module = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    return module


def _load_camera_for_contract_tests() -> types.ModuleType:
    """Load camera.py under an isolated package with small HA/media stubs."""
    install_stubs()
    core = sys.modules["homeassistant.core"]
    core.HomeAssistant = object

    class _ClientError(Exception):
        pass

    class _ClientTimeout:
        def __init__(self, **kwargs: object) -> None:
            self.kwargs = kwargs

    class _Camera:
        pass

    class _CameraCapabilities:
        def __init__(self, **kwargs: object) -> None:
            self.kwargs = kwargs

    class _Message:
        def __init__(self, *args: object, **kwargs: object) -> None:
            self.args = args
            self.kwargs = kwargs

    package_name = "abb_welcome_camera_session_contract"
    package = _module(package_name)
    package.__path__ = [str(PACKAGE_ROOT)]

    local_modules = {
        package_name: package,
        f"{package_name}.const": _module(
            f"{package_name}.const",
            CONF_PANEL_AUDIO="panel_audio",
            DEFAULT_PANEL_AUDIO=True,
            DOMAIN="abb_welcome",
            GO2RTC_RTSP_HOST="127.0.0.1",
            GO2RTC_RTSP_PORT=8554,
        ),
        f"{package_name}.device": _module(
            f"{package_name}.device",
            gateway_device_info=lambda *_args, **_kwargs: {},
        ),
        f"{package_name}.gateway_profile": _module(
            f"{package_name}.gateway_profile",
            GatewayCapability=gateway_profile.GatewayCapability,
            GatewayProfile=gateway_profile.GatewayProfile,
            MediaProfile=gateway_profile.MediaProfile,
        ),
        f"{package_name}.gateway_runtime": _module(
            f"{package_name}.gateway_runtime",
            GatewayRuntime=gateway_runtime.GatewayRuntime,
            TalkbackLease=gateway_runtime.TalkbackLease,
        ),
        f"{package_name}.intercom_dialer": _module(
            f"{package_name}.intercom_dialer",
            Door=_FakeDoor,
            IntercomDialer=_FakeDialer,
        ),
        f"{package_name}.media_pipeline": _module(
            f"{package_name}.media_pipeline",
            StreamSession=_FakeStreamSession,
        ),
        f"{package_name}.rtsp_server": _module(
            f"{package_name}.rtsp_server",
            AUDIO_RTP_CHANNEL=2,
            VIDEO_RTP_CHANNEL=0,
            RtspServer=object,
            RtspSession=_FakeRtspSession,
        ),
        f"{package_name}.streaming_state": _module(
            f"{package_name}.streaming_state",
            get_state=lambda *_args, **_kwargs: None,
            is_armed=lambda *_args, **_kwargs: False,
            is_pickup_allowed=lambda *_args, **_kwargs: False,
            is_stream_allowed=lambda *_args, **_kwargs: False,
            signal_armed_changed=lambda *_args, **_kwargs: "signal",
        ),
    }
    dependency_modules = {
        "aiohttp": _module(
            "aiohttp",
            ClientError=_ClientError,
            ClientSession=object,
            ClientTimeout=_ClientTimeout,
        ),
        "go2rtc_client": _module("go2rtc_client"),
        "go2rtc_client.ws": _module(
            "go2rtc_client.ws",
            Go2RtcWsClient=object,
            WebRTCAnswer=_Message,
            WebRTCCandidate=_Message,
            WebRTCOffer=_Message,
            WsError=_Message,
        ),
        "webrtc_models": _module(
            "webrtc_models",
            RTCIceCandidateInit=_Message,
        ),
        "homeassistant.components": _module("homeassistant.components"),
        "homeassistant.components.camera": _module(
            "homeassistant.components.camera",
            Camera=_Camera,
            CameraCapabilities=_CameraCapabilities,
            CameraEntityFeature=types.SimpleNamespace(STREAM=1),
            StreamType=types.SimpleNamespace(WEB_RTC="web_rtc"),
            WebRTCAnswer=_Message,
            WebRTCCandidate=_Message,
            WebRTCError=_Message,
            WebRTCSendMessage=object,
        ),
        "homeassistant.helpers.aiohttp_client": _module(
            "homeassistant.helpers.aiohttp_client",
            async_get_clientsession=lambda *_args, **_kwargs: None,
        ),
        "homeassistant.helpers.dispatcher": _module(
            "homeassistant.helpers.dispatcher",
            async_dispatcher_connect=lambda *_args, **_kwargs: (lambda: None),
        ),
        "homeassistant.helpers.entity_platform": _module(
            "homeassistant.helpers.entity_platform",
            AddEntitiesCallback=object,
        ),
    }

    names = {**dependency_modules, **local_modules}
    previous = {name: sys.modules.get(name) for name in names}
    sys.modules.update(names)
    try:
        full_name = f"{package_name}.camera"
        spec = importlib.util.spec_from_file_location(
            full_name,
            Path(PACKAGE_ROOT) / "camera.py",
        )
        assert spec is not None and spec.loader is not None
        camera_module = importlib.util.module_from_spec(spec)
        sys.modules[full_name] = camera_module
        spec.loader.exec_module(camera_module)
        return camera_module
    finally:
        for name, old_module in previous.items():
            if old_module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old_module


camera = _load_camera_for_contract_tests()


def _coordinator(
    *,
    panel_audio: bool,
    samples_per_packet: int = 80,
    packets_per_second: int = 100,
) -> object:
    profile = gateway_profile.MediaProfile(
        key="m22401-test",
        audio_clock_rate=8000,
        samples_per_packet=samples_per_packet,
        packets_per_second=packets_per_second,
    )
    return camera.StationStreamCoordinator(
        hass=_FakeHass(),
        entry_id="entry-1",
        dialer=_FakeDialer(),
        incoming_listener=None,
        door=_FakeDoor("Front door", "sip:door@example.test", "door-1"),
        camera_index=None,
        media_profile=profile,
        panel_audio=panel_audio,
        talkback_lease=gateway_runtime.TalkbackLease(),
    )


def test_panel_audio_kill_switch_filters_only_inbound_audio() -> None:
    async def _exercise() -> None:
        coordinator = _coordinator(panel_audio=False)
        client = _FakeRtspSession()
        coordinator._add_rtsp_play_session(client)

        coordinator._forward_audio(b"audio-from-panel")
        coordinator._forward_video(b"video-from-panel")
        started = coordinator.start_talkback("card-session")
        fed = coordinator.feed_talkback_pcm16le(
            b"\x00\x00" * 80,
            "card-session",
        )
        stopped = coordinator.stop_talkback("card-session")

        assert client.packets == [(0, b"video-from-panel")]
        assert started["owner"] == "card-session"
        assert fed["queued_frames_now"] == 1
        assert coordinator.session.feed_calls == [b"\x00\x00" * 80]
        assert stopped["owner"] == ""
        assert coordinator.session.start_calls == 1
        assert coordinator.session.stop_calls == 1
        await asyncio.sleep(0)

    asyncio.run(_exercise())


def test_mrange_ignores_legacy_panel_audio_false_and_keeps_rtsp_audio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _exercise() -> None:
        class _SetupDialer:
            def __init__(self, *, host: str, **_kwargs: object) -> None:
                self.host = host

            def set_camera_count_callback(self, callback: object) -> None:
                self.camera_count_callback = callback

            async def close(self) -> None:
                return None

        class _SetupRtspServer:
            port = 0
            session_count = 0
            url = ""

            def __init__(self, **_kwargs: object) -> None:
                pass

        monkeypatch.setattr(camera, "RtspServer", _SetupRtspServer)
        monkeypatch.setattr(
            camera.ABBWelcomeCamera,
            "async_write_ha_state",
            lambda _self: None,
            raising=False,
        )
        monkeypatch.setattr(
            camera,
            "get_state",
            lambda *_args: types.SimpleNamespace(
                armed=True,
                target_station_id="",
            ),
        )
        monkeypatch.setattr(camera, "is_stream_allowed", lambda *_args: True)

        profile = gateway_profile.get_gateway_profile(
            gateway_profile.GATEWAY_KIND_MRANGE
        )
        assert not profile.supports(
            gateway_profile.GatewayCapability.PANEL_AUDIO_DIAGNOSTIC
        )
        runtime = types.SimpleNamespace(
            talkback_lease=gateway_runtime.TalkbackLease(),
            intercom_dialer=_SetupDialer(host="192.0.2.1"),
        )
        entry_data = {
            "gateway_profile": profile,
            "runtime": runtime,
        }
        hass = _FakeHass()
        hass.data = {"abb_welcome": {"entry-1": entry_data}}
        unload_callbacks: list[object] = []
        entry = types.SimpleNamespace(
            entry_id="entry-1",
            data={
                "sip_username": "ha-client",
                "sip_password": "secret",
                "sip_domain": "example.test",
                "gateway_ip": "192.0.2.1",
                "gateway_uuid": "mrange-1",
                "doors": [
                    {
                        "name": "Front door",
                        "address": "sip:door@example.test",
                        "station_id": "door-1",
                    }
                ],
            },
            options={"panel_audio": False},
            async_on_unload=unload_callbacks.append,
        )
        entities: list[object] = []

        await camera.async_setup_entry(hass, entry, entities.extend)

        assert len(entities) == 1
        coordinator = entities[0]._coordinator
        assert coordinator.panel_audio is True
        assert unload_callbacks == []

        client = _FakeRtspSession()
        coordinator._add_rtsp_play_session(client)
        coordinator._forward_audio(b"mrange-panel-audio")
        assert client.packets == [(2, b"mrange-panel-audio")]

        sdp = await entities[0]._on_rtsp_describe()
        assert sdp is not None
        assert "m=audio 0 RTP/AVP 8\r\n" in sdp
        assert "a=rtpmap:8 PCMA/8000\r\n" in sdp

    asyncio.run(_exercise())


def test_cancelled_old_tone_cannot_release_reacquired_same_owner() -> None:
    async def _exercise() -> None:
        coordinator = _coordinator(panel_audio=True)
        tone_started = asyncio.Event()
        cancellation_seen = asyncio.Event()
        finish_cancelled_tone = asyncio.Event()

        class _DelayedCancelledToneSession(_FakeStreamSession):
            async def send_talkback_tone(
                self,
                **_kwargs: object,
            ) -> dict[str, object]:
                tone_started.set()
                try:
                    await asyncio.Future()
                except asyncio.CancelledError:
                    cancellation_seen.set()
                    await finish_cancelled_tone.wait()
                    raise

        coordinator.session = _DelayedCancelledToneSession()
        tone_task = asyncio.create_task(
            coordinator.send_talkback_tone(session_id="card-session")
        )
        await tone_started.wait()

        tone_task.cancel()
        await cancellation_seen.wait()
        assert coordinator._talkback_lease.release(
            coordinator,
            "card-session",
        )
        replacement_token = coordinator._talkback_lease.acquire(
            coordinator,
            "card-session",
        )

        finish_cancelled_tone.set()
        with pytest.raises(asyncio.CancelledError):
            await tone_task

        assert coordinator._talkback_lease.owns(
            coordinator,
            "card-session",
        )
        assert coordinator.talkback_owner == "card-session"
        assert coordinator._talkback_lease.release(
            coordinator,
            "card-session",
            token=replacement_token,
        )

    asyncio.run(_exercise())


async def _exercise_force_close_releases_owner_idempotently() -> None:
    coordinator = _coordinator(panel_audio=True)
    client = _FakeRtspSession()
    coordinator._add_rtsp_play_session(client)
    coordinator.session.active = True
    coordinator.start_talkback("card-session")

    await coordinator.force_close()
    await coordinator.force_close()

    assert client.close_calls == 1
    assert coordinator.session.close_calls == 1
    assert coordinator.talkback_owner == ""
    assert coordinator._talkback_lease.active is False


def test_force_close_releases_talkback_owner_idempotently() -> None:
    asyncio.run(_exercise_force_close_releases_owner_idempotently())


@pytest.mark.parametrize(
    ("samples_per_packet", "packets_per_second"),
    [(80, 100), (160, 50)],
    ids=("m22401", "mrange"),
)
def test_talkback_first_frame_watchdog_stops_and_releases_every_profile(
    monkeypatch: pytest.MonkeyPatch,
    samples_per_packet: int,
    packets_per_second: int,
) -> None:
    async def _exercise() -> None:
        coordinator = _coordinator(
            panel_audio=True,
            samples_per_packet=samples_per_packet,
            packets_per_second=packets_per_second,
        )
        client = _FakeRtspSession()
        coordinator._add_rtsp_play_session(client)
        monkeypatch.setattr(camera, "_TALKBACK_FIRST_FRAME_TIMEOUT", 0.01)

        coordinator.start_talkback("lost-browser")
        await asyncio.sleep(0.03)

        assert coordinator.session.stop_calls == 1
        assert coordinator.talkback_owner == ""
        assert coordinator._talkback_lease.active is False
        assert coordinator.client_count == 1

    asyncio.run(_exercise())


def test_talkback_pcm_watchdog_expires_even_with_another_viewer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _exercise() -> None:
        coordinator = _coordinator(panel_audio=True)
        card_client = _FakeRtspSession("card")
        other_viewer = _FakeRtspSession("other-viewer")
        coordinator._add_rtsp_play_session(card_client)
        coordinator._add_rtsp_play_session(other_viewer)
        monkeypatch.setattr(camera, "_TALKBACK_FIRST_FRAME_TIMEOUT", 1.0)
        monkeypatch.setattr(camera, "_TALKBACK_INACTIVITY_TIMEOUT", 0.01)

        coordinator.start_talkback("lost-browser")
        coordinator.feed_talkback_pcm16le(b"\x00\x00" * 80, "lost-browser")
        coordinator.detach_rtsp_session(card_client)
        await asyncio.sleep(0.03)

        assert coordinator._rtsp_play_sessions == [other_viewer]
        assert coordinator.session.stop_calls == 1
        assert coordinator._talkback_lease.active is False

    asyncio.run(_exercise())


def test_last_rtsp_detach_stops_talkback_before_video_grace() -> None:
    async def _exercise() -> None:
        coordinator = _coordinator(panel_audio=True)
        client = _FakeRtspSession()
        coordinator._add_rtsp_play_session(client)
        coordinator.start_talkback("card-session")
        coordinator.feed_talkback_pcm16le(b"\x00\x00" * 80, "card-session")

        coordinator.detach_rtsp_session(client)

        assert coordinator.session.stop_calls == 1
        assert coordinator._talkback_lease.active is False
        assert coordinator._close_task is not None
        assert coordinator._close_task.done() is False
        coordinator._cancel_close_task()
        await asyncio.sleep(0)

    asyncio.run(_exercise())


def test_stale_or_partial_pcm_watchdog_cannot_stop_fresh_audio() -> None:
    async def _exercise() -> None:
        coordinator = _coordinator(panel_audio=True)
        coordinator.start_talkback("card-session")
        stale_token = coordinator._talkback_watchdog_token
        stale_nonce = coordinator._talkback_watchdog_nonce
        assert stale_token is not None

        coordinator.feed_talkback_pcm16le(b"\x00\x00" * 80, "card-session")
        current_nonce = coordinator._talkback_watchdog_nonce
        assert current_nonce != stale_nonce
        await coordinator._talkback_watchdog(
            session_id="card-session",
            token=stale_token,
            nonce=stale_nonce,
            timeout=0,
        )
        assert coordinator.session.stop_calls == 0
        assert coordinator._talkback_lease.owns(
            coordinator,
            "card-session",
        )

        coordinator.session.feed_talkback_pcm16le = lambda _pcm: {
            "queued_frames_now": 0
        }
        coordinator.feed_talkback_pcm16le(b"\x00\x00", "card-session")
        assert coordinator._talkback_watchdog_nonce == current_nonce

        coordinator.stop_talkback("card-session")
        await asyncio.sleep(0)

    asyncio.run(_exercise())


def test_new_attach_waits_for_cancelled_grace_close_and_reopens_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _exercise() -> None:
        coordinator = _coordinator(panel_audio=True)
        close_started = asyncio.Event()
        allow_close_to_finish = asyncio.Event()

        class _SlowClosingStreamSession(_FakeStreamSession):
            def __init__(self) -> None:
                super().__init__()
                self.active = True
                self.closing = False
                self.open_calls = 0

            async def open(self) -> None:
                assert self.closing is False
                self.open_calls += 1
                self.active = True

            async def close(self) -> None:
                self.close_calls += 1
                self.closing = True
                close_started.set()
                await allow_close_to_finish.wait()
                self.active = False
                self.closing = False

        session = _SlowClosingStreamSession()
        coordinator.session = session
        old_client = _FakeRtspSession("old-client")
        coordinator._add_rtsp_play_session(old_client)
        monkeypatch.setattr(camera, "_TEARDOWN_GRACE_SECONDS", 0)

        coordinator.detach_rtsp_session(old_client)
        grace_close_task = coordinator._close_task
        assert grace_close_task is not None
        await asyncio.wait_for(close_started.wait(), timeout=1.0)

        new_client = _FakeRtspSession("new-client")
        attach_task = asyncio.create_task(
            coordinator.attach_rtsp_session(new_client)
        )
        for _ in range(10):
            await asyncio.sleep(0)
            if new_client in coordinator._rtsp_play_sessions:
                break

        assert coordinator._rtsp_play_sessions == [new_client]
        assert attach_task.done() is False
        assert session.closing is True
        assert session.open_calls == 0

        allow_close_to_finish.set()
        assert await asyncio.wait_for(attach_task, timeout=1.0) is True
        await asyncio.gather(grace_close_task, return_exceptions=True)

        assert grace_close_task.cancelled() is True
        assert session.close_calls == 1
        assert session.open_calls == 1
        assert session.active is True
        assert session.closing is False
        assert coordinator._rtsp_play_sessions == [new_client]
        assert coordinator.client_count == 1
        assert new_client.close_calls == 0
        assert coordinator.session.handlers == (
            coordinator._forward_video,
            coordinator._forward_audio,
        )

    asyncio.run(_exercise())


def test_remote_end_closes_clients_and_releases_owner_idempotently() -> None:
    async def _exercise() -> None:
        coordinator = _coordinator(panel_audio=True)
        client = _FakeRtspSession()
        coordinator._add_rtsp_play_session(client)
        coordinator.start_talkback("card-session")

        coordinator._on_gateway_call_ended("call-1", "remote_bye")
        coordinator._on_gateway_call_ended("call-1", "remote_bye")

        assert client.close_calls == 1
        assert coordinator.session.handlers == (None, None)
        assert coordinator.talkback_owner == ""
        assert coordinator._talkback_lease.active is False
        await asyncio.sleep(0)

    asyncio.run(_exercise())


def test_remote_end_releases_owner_even_without_rtsp_clients() -> None:
    async def _exercise() -> None:
        coordinator = _coordinator(panel_audio=True)
        coordinator.start_talkback("service-session")

        coordinator._on_gateway_call_ended("call-2", "remote_bye")
        coordinator._on_gateway_call_ended("call-2", "remote_bye")

        assert coordinator.talkback_owner == ""
        assert coordinator._talkback_lease.active is False
        await asyncio.sleep(0)

    asyncio.run(_exercise())


def test_cancel_during_ack_cleans_listener_stream_and_rtsp_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _exercise() -> None:
        sockets = [_BoundSocket(51000), _BoundSocket(52000)]
        allocated = iter(sockets)
        monkeypatch.setattr(
            media_pipeline,
            "best_local_ip_for",
            lambda _host: "127.0.0.1",
        )
        monkeypatch.setattr(
            media_pipeline,
            "_alloc_udp",
            lambda _bind_ip: next(allocated),
        )

        profile = gateway_profile.get_gateway_profile(
            gateway_profile.GATEWAY_KIND_M22401
        ).media_profile
        assert profile is not None
        ended: list[tuple[str, str]] = []
        listener = sip_listener.SipListener(
            host="192.0.2.1",
            username="ha",
            password="secret",
            domain="example.test",
            media_profile=profile,
            on_call_ended=lambda call_id, reason: ended.append((call_id, reason)),
        )
        writer = _SipWriter()
        listener._writer = writer
        listener._local_ip = "192.0.2.10"
        listener._local_port = 5061
        call_id = "cancelled-ack-call"
        listener._open_invites[call_id] = _pending_invite(
            _offer_text(
                "m=audio 41000 RTP/AVP 8",
                "a=rtpmap:8 PCMA/8000",
                "m=video 42000 RTP/AVP 102",
                "a=rtpmap:102 H264/90000",
                "a=sendonly",
            ),
            call_id=call_id,
        )

        ack_wait_started = asyncio.Event()

        class _ListenerAsyncioProxy:
            CancelledError = asyncio.CancelledError
            TimeoutError = asyncio.TimeoutError
            create_task = staticmethod(asyncio.create_task)
            shield = staticmethod(asyncio.shield)

            @staticmethod
            async def wait_for(awaitable: object, timeout: float) -> object:
                assert timeout == 3.0
                ack_wait_started.set()
                return await awaitable

        monkeypatch.setattr(sip_listener, "asyncio", _ListenerAsyncioProxy)

        dialer = _NoFallbackDialer()
        stream_session = media_pipeline.StreamSession(
            dialer=dialer,
            door=intercom_dialer.Door(
                "Front door",
                "sip:door-1@example.test",
                "door-1",
            ),
            gateway_host=dialer.host,
            incoming_listener=listener,
            pickup_allowed=lambda: True,
            media_profile=profile,
        )
        coordinator = _coordinator(panel_audio=True)
        coordinator.session = stream_session
        rtsp_session = _FakeRtspSession("cancelled-rtsp")

        attach_task = asyncio.create_task(
            coordinator.attach_rtsp_session(rtsp_session)
        )
        await asyncio.wait_for(ack_wait_started.wait(), timeout=1.0)
        attach_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await attach_task

        wire = bytes(writer.data)
        assert wire.startswith(b"SIP/2.0 200 OK\r\n")
        assert wire.count(b"BYE sip:door-1@192.0.2.20:5061;transport=tls ") == 1
        assert listener._open_invites == {}
        assert listener._accepted_dialogs == {}
        assert listener._ended_dialog_reasons[call_id] == "local_bye"
        assert ended == [(call_id, "local_bye")]
        assert dialer.dial_calls == 0
        assert dialer.hangup_calls == 0
        assert [sock.close_calls for sock in sockets] == [1, 1]
        assert stream_session.active is False
        assert stream_session._video_sock is None
        assert stream_session._audio_sock is None
        assert stream_session._on_video_packet is None
        assert stream_session._on_audio_packet is None
        assert coordinator._rtsp_play_sessions == []
        assert rtsp_session.close_calls == 1

    asyncio.run(_exercise())

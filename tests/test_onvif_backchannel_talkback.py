"""Ownership, queueing and watchdog contracts for ONVIF talkback."""

from __future__ import annotations

import asyncio
import struct
from collections.abc import Callable

import pytest
from test_pr3_session_integration import _coordinator, camera, media_pipeline


def _install_pcma_sink(
    coordinator: object,
    *,
    samples_per_packet: int = 80,
) -> list[bytes]:
    """Install the media boundary expected by ``feed_talkback_pcma``."""
    received: list[bytes] = []
    buffered = bytearray()

    def feed(pcma: bytes) -> dict[str, int]:
        received.append(pcma)
        buffered.extend(pcma)
        queued = 0
        while len(buffered) >= samples_per_packet:
            del buffered[:samples_per_packet]
            queued += 1
        return {"queued_frames_now": queued}

    coordinator.session.feed_talkback_pcma = feed
    return received


async def _cancel_owner(coordinator: object, owner: str) -> None:
    coordinator.stop_talkback(owner)
    # Let the watchdog task observe its cancellation before asyncio.run closes
    # the loop, which also makes leaked lifecycle tasks visible to the test.
    await asyncio.sleep(0)


def test_first_pcma_frame_lazy_acquires_one_owner_scoped_talkback() -> None:
    async def _exercise() -> None:
        coordinator = _coordinator(panel_audio=True)
        received = _install_pcma_sink(coordinator)
        owner = "onvif:rtsp-00000001"

        first = coordinator.feed_talkback_pcma(b"\xd5" * 80, owner)
        second = coordinator.feed_talkback_pcma(b"\x55" * 80, owner)
        competing = coordinator.feed_talkback_pcma(
            b"\x11" * 80,
            "onvif:rtsp-00000002",
        )

        assert coordinator.session.start_calls == 1
        assert received == [b"\xd5" * 80, b"\x55" * 80]
        assert first["queued_frames_now"] == 1
        assert second["queued_frames_now"] == 1
        assert competing["ignored"] is True
        assert competing["ignore_reason"] == "talkback_session_owner_mismatch"
        assert coordinator.talkback_owner == owner

        stopped = coordinator.stop_talkback(owner)
        duplicate_stop = coordinator.stop_talkback(owner)
        await asyncio.sleep(0)

        assert stopped.get("ignored") is not True
        assert duplicate_stop["ignored"] is True
        assert coordinator.session.stop_calls == 1
        assert coordinator._talkback_lease.active is False

    asyncio.run(_exercise())


def test_camera_teardown_stops_and_releases_backchannel_owner_idempotently() -> None:
    async def _exercise() -> None:
        coordinator = _coordinator(panel_audio=True)
        _install_pcma_sink(coordinator)
        rtsp_session = type(
            "BackchannelSession",
            (),
            {
                "session_id": "00000001",
                "has_backchannel": True,
                "close": lambda _self: None,
            },
        )()
        coordinator._add_rtsp_play_session(rtsp_session)
        owner = "onvif:00000001"
        coordinator.feed_talkback_pcma(b"\xd5" * 80, owner)

        entity = camera.ABBWelcomeCamera.__new__(camera.ABBWelcomeCamera)
        entity._attr_name = "Front door"
        entity._camera_index = None
        entity._coordinator = coordinator
        entity._rtsp = type("RtspState", (), {"session_count": 0})()
        entity.async_write_ha_state = lambda: None

        await entity._on_rtsp_teardown(rtsp_session)
        await entity._on_rtsp_teardown(rtsp_session)
        coordinator._cancel_close_task()
        await asyncio.sleep(0)

        assert coordinator.session.stop_calls == 1
        assert coordinator._talkback_lease.active is False
        assert coordinator.client_count == 0

    asyncio.run(_exercise())


@pytest.mark.parametrize(
    ("first_timeout", "inactivity_timeout", "payload_size"),
    [
        (1.0, 0.01, 80),
        (0.01, 1.0, 40),
    ],
    ids=("inactivity-after-frame", "partial-first-frame"),
)
def test_watchdog_stops_and_releases_onvif_owner_once(
    monkeypatch: pytest.MonkeyPatch,
    first_timeout: float,
    inactivity_timeout: float,
    payload_size: int,
) -> None:
    async def _exercise() -> None:
        coordinator = _coordinator(panel_audio=True)
        _install_pcma_sink(coordinator)
        owner = "onvif:rtsp-watchdog"
        monkeypatch.setattr(camera, "_TALKBACK_FIRST_FRAME_TIMEOUT", first_timeout)
        monkeypatch.setattr(
            camera,
            "_TALKBACK_INACTIVITY_TIMEOUT",
            inactivity_timeout,
        )

        stats = coordinator.feed_talkback_pcma(b"\xd5" * payload_size, owner)
        assert stats["queued_frames_now"] == (1 if payload_size == 80 else 0)
        await asyncio.sleep(0.03)

        assert coordinator.session.stop_calls == 1
        assert coordinator._talkback_lease.active is False
        ignored = coordinator.stop_talkback(owner)
        assert ignored["ignored"] is True
        assert coordinator.session.stop_calls == 1

    asyncio.run(_exercise())


@pytest.mark.parametrize("stale_guard", ["nonce", "token"])
def test_stale_watchdog_cannot_stop_a_fresh_onvif_owner(
    stale_guard: str,
) -> None:
    async def _exercise() -> None:
        coordinator = _coordinator(panel_audio=True)
        _install_pcma_sink(coordinator)
        old_owner = "onvif:old-rtsp-session"
        new_owner = "onvif:new-rtsp-session"

        coordinator.feed_talkback_pcma(b"\xd5" * 80, old_owner)
        old_token = coordinator._talkback_watchdog_token
        old_nonce = coordinator._talkback_watchdog_nonce
        assert old_token is not None
        coordinator.stop_talkback(old_owner)

        coordinator.feed_talkback_pcma(b"\x55" * 80, new_owner)
        new_token = coordinator._talkback_watchdog_token
        new_nonce = coordinator._talkback_watchdog_nonce
        assert new_token is not None and new_token != old_token
        assert new_nonce != old_nonce

        await coordinator._talkback_watchdog(
            session_id=(new_owner if stale_guard == "nonce" else old_owner),
            token=(new_token if stale_guard == "nonce" else old_token),
            nonce=(old_nonce if stale_guard == "nonce" else new_nonce),
            timeout=0,
        )

        assert coordinator._talkback_lease.owns(coordinator, new_owner)
        assert coordinator.talkback_owner == new_owner
        # The only stop so far belongs to the explicitly terminated old owner.
        assert coordinator.session.stop_calls == 1
        await _cancel_owner(coordinator, new_owner)
        assert coordinator.session.stop_calls == 2

    asyncio.run(_exercise())


class _DatagramTransport:
    def __init__(self) -> None:
        self.packets: list[tuple[bytes, tuple[str, int]]] = []

    def sendto(self, packet: bytes, destination: tuple[str, int]) -> None:
        self.packets.append((packet, destination))


async def _wait_until(predicate: Callable[[], bool]) -> None:
    while not predicate():
        await asyncio.sleep(0)


def test_pcma_sender_rechunks_without_reencoding_or_idle_rtp() -> None:
    async def _exercise() -> None:
        transport = _DatagramTransport()
        sender = media_pipeline._PCMATalkSender(
            transport,
            ("192.0.2.30", 40000),
            payload_type=8,
            samples_per_packet=80,
            packet_rate=100,
        )
        await sender.start()
        try:
            await asyncio.sleep(0.02)
            assert transport.packets == []

            sender.start_talk()
            assert sender.feed_pcma(b"\x35" * 79) == 0
            await asyncio.sleep(0.02)
            assert transport.packets == []

            assert sender.feed_pcma(b"\x7f") == 1
            await asyncio.wait_for(
                _wait_until(lambda: len(transport.packets) == 1),
                timeout=1,
            )
            packet, destination = transport.packets[0]
            assert destination == ("192.0.2.30", 40000)
            assert packet[0] >> 6 == 2
            assert packet[1] & 0x7F == 8
            assert packet[1] & 0x80
            assert len(packet) == 12 + 80
            assert packet[12:] == (b"\x35" * 79) + b"\x7f"
            assert struct.unpack_from("!I", packet, 4)[0] == sender.timestamp - 80

            sender.stop_talk()
            packet_count = len(transport.packets)
            await asyncio.sleep(0.02)
            assert len(transport.packets) == packet_count
        finally:
            await sender.stop()

    asyncio.run(_exercise())

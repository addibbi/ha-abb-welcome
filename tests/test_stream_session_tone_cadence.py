"""Media-profile cadence contract for generated talkback tones."""

from __future__ import annotations

import asyncio
from unittest.mock import patch

import pytest
from conftest import load_modules

MODULES = load_modules("gateway_profile", "media_pipeline")
PROFILES = MODULES["gateway_profile"]
MEDIA = MODULES["media_pipeline"]


class _FakeTalkSender:
    active = True

    def __init__(self) -> None:
        self.frames: list[bytes] = []
        self.start_calls = 0
        self.stop_calls = 0
        self.drain_calls = 0

    def start_talk(self) -> None:
        self.start_calls += 1

    def feed_pcm16le(self, pcm: bytes) -> int:
        self.frames.append(pcm)
        return 1

    async def drain(self) -> None:
        self.drain_calls += 1

    def stop_talk(self) -> None:
        self.stop_calls += 1

    def stats(self) -> dict[str, object]:
        return {"active": self.active, "talking": False}


async def _exercise_tone(kind: str) -> tuple[_FakeTalkSender, list[float]]:
    profile = PROFILES.get_gateway_profile(kind)
    assert profile.media_profile is not None
    session = MEDIA.StreamSession(
        dialer=object(),
        door=object(),
        gateway_host="192.0.2.10",
        media_profile=profile.media_profile,
    )
    sender = _FakeTalkSender()
    session._talk_sender = sender
    sleeps: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    with patch.object(MEDIA.asyncio, "sleep", new=_fake_sleep):
        stats = await session.send_talkback_tone(duration_ms=100)

    assert stats == {"active": True, "talking": False}
    return sender, sleeps


@pytest.mark.parametrize(
    ("kind", "samples_per_packet", "packets_per_second", "interval"),
    [
        (PROFILES.GATEWAY_KIND_M22401, 80, 100, 0.01),
        (PROFILES.GATEWAY_KIND_MRANGE, 160, 50, 0.02),
    ],
)
def test_generated_tone_uses_media_profile_packet_cadence(
    kind: str,
    samples_per_packet: int,
    packets_per_second: int,
    interval: float,
) -> None:
    sender, sleeps = asyncio.run(_exercise_tone(kind))

    expected_frames = packets_per_second // 10
    assert len(sender.frames) == expected_frames
    assert all(len(frame) == samples_per_packet * 2 for frame in sender.frames)
    assert sleeps == pytest.approx([interval] * expected_frames)
    assert sender.start_calls == 1
    assert sender.drain_calls == 1
    assert sender.stop_calls == 1

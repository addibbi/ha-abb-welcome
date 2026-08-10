"""Cancellation cleanup tests for the outbound SIP media dialer."""

from __future__ import annotations

import asyncio
import time

import pytest
from conftest import load_modules

dialer_module = load_modules("intercom_dialer")["intercom_dialer"]


class _FakeWriter:
    def __init__(self) -> None:
        self.closed = False
        self.waited_closed = False

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        self.waited_closed = True


async def _exercise_cancelled_dial() -> None:
    dialer = dialer_module.IntercomDialer(
        host="192.0.2.1",
        username="client",
        password="secret",
        domain="example.test",
    )
    writer = _FakeWriter()
    reader_task = asyncio.create_task(asyncio.Event().wait())
    await asyncio.sleep(0)
    dialer._reader = object()
    dialer._writer = writer
    dialer._reader_task = reader_task
    dialer._registered = True
    dialer._inbound_queue.put_nowait(object())

    async def _already_connected() -> None:
        return None

    async def _cancel_during_invite(
        door: dialer_module.Door,
        audio_port: int,
        video_port: int,
    ) -> None:
        del audio_port, video_port
        dialer._pending_camera_count_target = dialer_module.CallTarget(
            door=door,
            call_id="pending-call@example.test",
            created_at=time.monotonic(),
        )
        raise asyncio.CancelledError

    dialer.ensure_connected = _already_connected
    dialer._dial_locked = _cancel_during_invite
    door = dialer_module.Door(
        "Front door",
        "sip:front@example.test",
        "front",
    )

    with pytest.raises(asyncio.CancelledError):
        await dialer.dial(door, audio_port=4000, video_port=4002)

    assert dialer._reader is None
    assert dialer._writer is None
    assert dialer._reader_task is None
    assert dialer._registered is False
    assert dialer._call is None
    assert dialer._pending_camera_count_target is None
    assert dialer.camera_count_target is None
    assert dialer._inbound_queue.empty()
    assert dialer._lock.locked() is False
    assert writer.closed is True
    assert writer.waited_closed is True
    assert reader_task.cancelled() is True


def test_cancelled_dial_resets_connection_and_pending_target() -> None:
    asyncio.run(_exercise_cancelled_dial())

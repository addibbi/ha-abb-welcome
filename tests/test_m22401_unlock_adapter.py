"""Fail-closed M22401 unlock orchestration contracts.

These tests deliberately keep SIP I/O behind fakes.  They specify which
result may trigger the outbound ``INVITE -> MESSAGE -> BYE`` fallback:
``None`` means that no matching accepted incoming dialog exists, while
``False`` means a command may already have been sent and therefore must never
be retried on a second dialog.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from conftest import load_modules

MODULES = load_modules("gateway_profile", "gateway_runtime")
PROFILE = MODULES["gateway_profile"]
RUNTIME = MODULES["gateway_runtime"]


def _door() -> dict[str, Any]:
    return {
        "name": "Front door",
        "station_id": "100000001",
        "address": "sip:100000001@sip.example.invalid",
        "body": "1",
    }


def _runtime(*, listener: Any = None, dialer: Any = None) -> Any:
    adapter_type = getattr(RUNTIME, "M22401UnlockAdapter")
    return RUNTIME.GatewayRuntime(
        profile=PROFILE.get_gateway_profile(PROFILE.GATEWAY_KIND_M22401),
        coordinator=object(),
        unlock_adapter=adapter_type(),
        sip_listener=listener,
        intercom_dialer=dialer,
    )


def test_matching_accepted_dialog_is_preferred_over_outbound_fallback() -> None:
    listener = SimpleNamespace(unlock_accepted_call=AsyncMock(return_value=True))
    dialer = SimpleNamespace(unlock_door=AsyncMock(return_value=True))
    runtime = _runtime(listener=listener, dialer=dialer)

    result = asyncio.run(runtime.async_unlock(object(), _door()))

    assert result is True
    listener.unlock_accepted_call.assert_awaited_once()
    args = listener.unlock_accepted_call.await_args.args
    assert args[:2] == ("100000001", "1")
    dialer.unlock_door.assert_not_awaited()


def test_failed_or_uncertain_incoming_message_never_falls_back_or_retries() -> None:
    listener = SimpleNamespace(unlock_accepted_call=AsyncMock(return_value=False))
    dialer = SimpleNamespace(unlock_door=AsyncMock(return_value=True))
    runtime = _runtime(listener=listener, dialer=dialer)

    result = asyncio.run(runtime.async_unlock(object(), _door()))

    assert result is False
    listener.unlock_accepted_call.assert_awaited_once()
    dialer.unlock_door.assert_not_awaited()


def test_only_absent_incoming_dialog_uses_one_outbound_dialog() -> None:
    listener = SimpleNamespace(unlock_accepted_call=AsyncMock(return_value=None))
    dialer = SimpleNamespace(unlock_door=AsyncMock(return_value=True))
    runtime = _runtime(listener=listener, dialer=dialer)

    result = asyncio.run(runtime.async_unlock(object(), _door()))

    assert result is True
    listener.unlock_accepted_call.assert_awaited_once()
    dialer.unlock_door.assert_awaited_once()
    args = dialer.unlock_door.await_args.args
    target, body = args[:2]
    assert target.name == "Front door"
    assert target.station_id == "100000001"
    assert target.address == "sip:100000001@sip.example.invalid"
    assert body == "1"


def test_cancelled_incoming_unlock_propagates_without_outbound_command() -> None:
    listener = SimpleNamespace(
        unlock_accepted_call=AsyncMock(side_effect=asyncio.CancelledError)
    )
    dialer = SimpleNamespace(unlock_door=AsyncMock(return_value=True))
    runtime = _runtime(listener=listener, dialer=dialer)

    async def exercise() -> None:
        with pytest.raises(asyncio.CancelledError):
            await runtime.async_unlock(object(), _door())

    asyncio.run(exercise())
    dialer.unlock_door.assert_not_awaited()


@pytest.mark.parametrize("missing", ["listener", "dialer"])
def test_missing_transport_fails_closed_without_duplicate_command(missing: str) -> None:
    listener = SimpleNamespace(unlock_accepted_call=AsyncMock(return_value=None))
    dialer = SimpleNamespace(unlock_door=AsyncMock(return_value=False))
    if missing == "listener":
        listener = None
    else:
        dialer = None
    runtime = _runtime(listener=listener, dialer=dialer)

    result = asyncio.run(runtime.async_unlock(object(), _door()))

    assert result is False
    if listener is not None:
        listener.unlock_accepted_call.assert_awaited_once()
    if listener is None and dialer is not None:
        dialer.unlock_door.assert_not_awaited()


def test_factory_registers_m22401_adapter_and_profile_capability() -> None:
    profile = PROFILE.get_gateway_profile(PROFILE.GATEWAY_KIND_M22401)

    assert profile.supports(PROFILE.GatewayCapability.UNLOCK)
    assert profile.unlock_adapter is PROFILE.UnlockAdapterType.M22401_DIALOG
    assert isinstance(RUNTIME.create_unlock_adapter(profile), RUNTIME.M22401UnlockAdapter)

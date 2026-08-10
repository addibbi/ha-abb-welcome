"""Runtime contract shared by gateway profiles and entity platforms."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from .gateway_profile import GatewayProfile, UnlockAdapterType


class UnlockAdapter(Protocol):
    """Strategy used to operate one door without exposing model branches."""

    async def async_unlock(
        self,
        hass: Any,
        runtime: GatewayRuntime,
        door: dict[str, Any],
    ) -> bool:
        """Operate ``door`` and return a confirmed result."""


class MRangeUnlockAdapter:
    """Run the existing synchronous MRANGE unlock client off the event loop."""

    async def async_unlock(
        self,
        hass: Any,
        runtime: GatewayRuntime,
        door: dict[str, Any],
    ) -> bool:
        if runtime.sip_client is None:
            return False
        return bool(
            await hass.async_add_executor_job(runtime.sip_client.unlock_door, door)
        )


class UnavailableUnlockAdapter:
    """Fail closed while a profile has no verified unlock strategy."""

    async def async_unlock(
        self,
        hass: Any,
        runtime: GatewayRuntime,
        door: dict[str, Any],
    ) -> bool:
        return False


_UNLOCK_ADAPTER_FACTORIES = {
    UnlockAdapterType.UNAVAILABLE: UnavailableUnlockAdapter,
    UnlockAdapterType.MRANGE_SIP: MRangeUnlockAdapter,
}


def create_unlock_adapter(profile: GatewayProfile) -> UnlockAdapter:
    """Build the adapter explicitly selected by ``profile``."""
    try:
        factory = _UNLOCK_ADAPTER_FACTORIES[profile.unlock_adapter]
    except KeyError as err:
        raise ValueError(
            f"No unlock adapter registered for {profile.unlock_adapter.value!r}"
        ) from err
    return factory()


@dataclass(slots=True)
class GatewayRuntime:
    """Entry-scoped components exposed through one stable contract."""

    profile: GatewayProfile
    coordinator: Any
    unlock_adapter: UnlockAdapter
    sip_client: Any | None = None
    sip_listener: Any | None = None
    intercom_dialer: Any | None = None
    door_provider: Any | None = None

    async def async_unlock(self, hass: Any, door: dict[str, Any]) -> bool:
        """Unlock through the profile-selected strategy."""
        return await self.unlock_adapter.async_unlock(hass, self, door)

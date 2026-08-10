"""Runtime contract shared by gateway profiles and entity platforms."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from .gateway_profile import GatewayProfile, UnlockAdapterType

_LEGACY_TALKBACK_OWNER = "__legacy_service_owner__"


@dataclass(slots=True)
class TalkbackLease:
    """Entry-wide exclusive ownership for every talkback transport."""

    _holder: object | None = None
    _owner: str = ""
    _generation: int = 0

    @staticmethod
    def owner_key(session_id: str) -> str:
        """Map the legacy empty service field to one stable owner."""
        return str(session_id or "").strip() or _LEGACY_TALKBACK_OWNER

    @property
    def active(self) -> bool:
        return self._holder is not None

    @property
    def public_owner(self) -> str:
        return "" if self._owner == _LEGACY_TALKBACK_OWNER else self._owner

    def acquire(self, holder: object, session_id: str) -> int:
        """Acquire idempotently and return a token protecting against ABA."""
        owner = self.owner_key(session_id)
        if self._holder is None:
            self._generation += 1
            self._holder = holder
            self._owner = owner
            return self._generation
        if self._holder is holder and self._owner == owner:
            return self._generation
        raise RuntimeError("talkback is already owned by another session")

    def owns(self, holder: object, session_id: str) -> bool:
        """Return whether this exact holder and owner hold the lease."""
        return self._holder is holder and self._owner == self.owner_key(session_id)

    def owner_for(self, holder: object) -> str:
        """Return the public owner only when ``holder`` owns this lease."""
        return self.public_owner if self._holder is holder else ""

    def held_by(self, holder: object) -> bool:
        """Return whether ``holder`` owns the lease, including legacy owners."""
        return self._holder is holder

    def release(
        self,
        holder: object,
        session_id: str | None = None,
        *,
        token: int | None = None,
    ) -> bool:
        """Release matching ownership; stale callers cannot stop a new owner."""
        if self._holder is not holder:
            return False
        if session_id is not None and self._owner != self.owner_key(session_id):
            return False
        if token is not None and token != self._generation:
            return False
        self._holder = None
        self._owner = ""
        return True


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
    talkback_lease: TalkbackLease = field(default_factory=TalkbackLease)

    async def async_unlock(self, hass: Any, door: dict[str, Any]) -> bool:
        """Unlock through the profile-selected strategy."""
        return await self.unlock_adapter.async_unlock(hass, self, door)

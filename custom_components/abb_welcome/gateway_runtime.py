"""Runtime contract shared by gateway profiles and entity platforms."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Protocol

from .gateway_profile import GatewayProfile, UnlockAdapterType
from .intercom_dialer import Door

_LEGACY_TALKBACK_OWNER = "__legacy_service_owner__"
_LOGGER = logging.getLogger(__name__)
_STATION_ID_RE = re.compile(r"^[A-Za-z0-9_.+\-]{1,64}$")
_SIP_ADDRESS_RE = re.compile(
    r"^sip:([A-Za-z0-9_.+\-]{1,64})@([^\s;>]+)(?:;[^\r\n]*)?$",
    re.IGNORECASE,
)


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

    def owns_token(self, holder: object, session_id: str, token: int) -> bool:
        """Return whether holder, owner and ABA generation still match."""
        return (
            self._holder is holder
            and self._owner == self.owner_key(session_id)
            and self._generation == token
        )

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


@dataclass(slots=True)
class M22401UnlockAdapter:
    """Prefer a confirmed incoming dialog, then use one outbound dialog."""

    _inflight: bool = False

    @staticmethod
    def _validated_door(raw: dict[str, Any]) -> Door | None:
        station_id = str(raw.get("station_id") or "").strip()
        address = str(raw.get("address") or "").strip()
        name = str(raw.get("name") or station_id).strip()
        if (
            not _STATION_ID_RE.fullmatch(station_id)
            or any(char.isspace() for char in address)
            or "\r" in name
            or "\n" in name
        ):
            return None
        match = _SIP_ADDRESS_RE.fullmatch(address)
        if match is None or match.group(1) != station_id:
            return None
        return Door(name=name or station_id, address=address, station_id=station_id)

    async def async_unlock(
        self,
        hass: Any,
        runtime: GatewayRuntime,
        door: dict[str, Any],
    ) -> bool:
        """Send at most one unlock command for one button invocation."""
        del hass
        if self._inflight:
            _LOGGER.warning("[abb] refusing concurrent M22401 unlock command")
            return False
        self._inflight = True
        try:
            target = self._validated_door(door)
            listener = runtime.sip_listener
            dialer = runtime.intercom_dialer
            if target is None or listener is None:
                return False

            async def _operate() -> bool:
                # Only ``None`` means that no accepted dialog exists and permits
                # an outbound fallback. False includes every rejected or uncertain
                # result, where a second command could operate the lock twice.
                try:
                    incoming = await listener.unlock_accepted_call(
                        target.station_id,
                        "1",
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as err:  # noqa: BLE001
                    _LOGGER.warning(
                        "[abb] accepted-dialog unlock failed closed for "
                        "station=%s: %s",
                        target.station_id,
                        err,
                    )
                    return False
                if incoming is not None:
                    return incoming is True

                if dialer is None:
                    return False

                try:
                    return bool(await dialer.unlock_door(target, "1"))
                except asyncio.CancelledError:
                    raise
                except Exception as err:  # noqa: BLE001
                    _LOGGER.warning(
                        "[abb] outbound unlock failed closed for station=%s: %s",
                        target.station_id,
                        err,
                    )
                    return False

            operation = asyncio.create_task(
                _operate(),
                name="abb_m22401_unlock_operation",
            )
            try:
                return await asyncio.shield(operation)
            except asyncio.CancelledError:
                # The SIP write may already have reached the panel. Keep the
                # global non-queue guard until the one bounded operation reaches
                # a terminal result, even if the service caller disconnects or
                # is cancelled repeatedly.
                while not operation.done():
                    try:
                        await asyncio.shield(operation)
                    except asyncio.CancelledError:
                        continue
                if not operation.cancelled():
                    operation.exception()
                raise
        finally:
            self._inflight = False


_UNLOCK_ADAPTER_FACTORIES = {
    UnlockAdapterType.UNAVAILABLE: UnavailableUnlockAdapter,
    UnlockAdapterType.MRANGE_SIP: MRangeUnlockAdapter,
    UnlockAdapterType.M22401_DIALOG: M22401UnlockAdapter,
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

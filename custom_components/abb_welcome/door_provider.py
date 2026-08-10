"""Door topology providers shared by gateway profiles."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .gateway_profile import GatewayProfile

_STATION_ID_RE = re.compile(r"^[A-Za-z0-9_.+-]{1,64}$")
_CSEQ_INVITE_RE = re.compile(r"^[1-9][0-9]*\s+INVITE$", re.IGNORECASE)
_SIP_IDENTITY_RE = re.compile(
    r"sip:([^@;>\s]+)@([^;>\s]+)", re.IGNORECASE
)


def _sip_identity(value: object) -> tuple[str, str]:
    match = _SIP_IDENTITY_RE.search(str(value or ""))
    return (match.group(1), match.group(2)) if match else ("", "")


@dataclass(slots=True)
class DoorProvider:
    """Expose stored doors and safely learn missing stations from SIP calls."""

    hass: Any
    entry: Any
    coordinator: Any
    profile: GatewayProfile
    allowed_source_hosts: frozenset[str]
    on_changed: Callable[[str, int], None] | None = None
    _pending: dict[str, dict[str, Any]] = field(default_factory=dict)

    @property
    def doors(self) -> list[dict[str, Any]]:
        """Return a defensive copy of the current normalized topology."""
        return [dict(door) for door in (self.entry.data.get("doors", []) or [])]

    def name_for(self, station_id: str) -> str:
        """Return the configured display name for ``station_id``."""
        for door in self.doors:
            if str(door.get("station_id", "")).strip() == station_id:
                return str(door.get("name") or station_id)
        pending = next(
            (
                door
                for door in self._pending.values()
                if door.get("station_id") == station_id
            ),
            None,
        )
        return str(pending.get("name") or station_id) if pending else station_id

    def stage_from_invite(self, call: Any) -> bool:
        """Stage a missing door learned from a validated gateway INVITE.

        The listener owns a connection to the configured gateway, so callers
        must pass that peer explicitly.  Persistence is delayed until the SIP
        call ends; a malformed or unrelated frame never creates a door.
        """
        if not self.profile.door_provider.learn_from_invite:
            return False
        if str(getattr(call, "source_host", "") or "") not in (
            self.allowed_source_hosts
        ):
            return False
        call_id = str(getattr(call, "call_id", "") or "").strip()
        station_id = str(getattr(call, "caller_user", "") or "").strip()
        sip_domain = str(self.entry.data.get("sip_domain") or "").strip()
        caller_user, caller_domain = _sip_identity(
            getattr(call, "caller_uri", "")
        )
        expected_user = str(self.entry.data.get("sip_username") or "").strip()
        to_user, _to_domain = _sip_identity(getattr(call, "to_header", ""))
        if (
            not call_id
            or "\r" in call_id
            or "\n" in call_id
            or len(call_id) > 256
            or not sip_domain
            or not _STATION_ID_RE.fullmatch(station_id)
            or caller_user != station_id
            or caller_domain.casefold() != sip_domain.casefold()
            or (expected_user and to_user != expected_user)
            or not str(getattr(call, "via_header", "") or "").strip()
            or not _CSEQ_INVITE_RE.fullmatch(
                str(getattr(call, "cseq", "") or "").strip()
            )
        ):
            return False
        if any(
            str(door.get("station_id", "")).strip() == station_id
            for door in self.doors
        ):
            return False
        self._pending[call_id] = {
            "name": f"Outdoor Station {station_id}",
            "address": f"sip:{station_id}@{sip_domain}",
            "station_id": station_id,
            "body": "1",
        }
        return True

    def finish_call(self, call_id: str) -> bool:
        """Persist the staged candidate for ``call_id`` exactly once."""
        candidate = self._pending.pop(str(call_id or "").strip(), None)
        if candidate is None:
            return False
        doors = self.doors
        station_id = candidate["station_id"]
        address = candidate["address"]
        if any(
            str(door.get("station_id", "")).strip() == station_id
            or str(door.get("address", "")).strip() == address
            for door in doors
        ):
            return False
        doors.append(candidate)
        self.hass.config_entries.async_update_entry(
            self.entry,
            data={**self.entry.data, "doors": doors},
        )
        update_doors = getattr(self.coordinator, "update_doors", None)
        if callable(update_doors):
            update_doors(doors)
        if self.on_changed is not None:
            self.on_changed("invite_door_discovered", len(doors))
        return True

    def discard_call(self, call_id: str) -> None:
        """Forget an untrusted or aborted staged candidate."""
        self._pending.pop(str(call_id or "").strip(), None)

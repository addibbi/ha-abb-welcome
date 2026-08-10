"""Deterministic config-entry migration across known ABB Welcome forks."""

from __future__ import annotations

import re
from collections.abc import Mapping

from .const import CONF_GATEWAY_KIND, CONF_PORTAL_URL, DEFAULT_PORTAL_URL
from .gateway_profile import GATEWAY_KIND_M22401, GATEWAY_KIND_MRANGE

TARGET_VERSION = 2
TARGET_MINOR_VERSION = 2

_DEVICE_TYPE_TO_KIND = {
    "ip_gateway": GATEWAY_KIND_MRANGE,
    "wifi_panel": GATEWAY_KIND_M22401,
}
_KNOWN_KINDS = frozenset(_DEVICE_TYPE_TO_KIND.values())
_STATION_ID_RE = re.compile(r"^[A-Za-z0-9_.+-]{1,64}$")
_SIP_ADDRESS_RE = re.compile(
    r"^sip:([^@;>\s]+)@([^;>\s]+)(?:;[^\s]*)?$", re.IGNORECASE
)
_MISSING = object()


class MigrationError(ValueError):
    """Raised when an entry cannot be classified without guessing."""


def _resolve_kind(
    data: Mapping[str, object], *, version: int, minor_version: int
) -> str:
    raw_kind = data.get(CONF_GATEWAY_KIND, _MISSING)
    raw_device_type = data.get("device_type", _MISSING)
    kind = raw_kind if raw_kind in _KNOWN_KINDS else None
    legacy_kind = _DEVICE_TYPE_TO_KIND.get(raw_device_type)

    if raw_kind is not _MISSING and kind is None:
        raise MigrationError(f"unknown gateway_kind: {raw_kind!r}")
    if raw_device_type is not _MISSING and legacy_kind is None:
        raise MigrationError(f"unknown device_type: {raw_device_type!r}")
    if kind is not None and legacy_kind is not None and kind != legacy_kind:
        if (
            version == 2
            and minor_version == 1
            and kind == GATEWAY_KIND_MRANGE
            and raw_device_type == "wifi_panel"
        ):
            return GATEWAY_KIND_M22401
        raise MigrationError("conflicting gateway discriminators")
    if kind is not None:
        return kind
    if legacy_kind is not None:
        return legacy_kind
    if version == 1:
        return GATEWAY_KIND_MRANGE
    raise MigrationError("gateway discriminator missing from a version-2 entry")


def _merge_discovered_door(data: dict[str, object], kind: str) -> None:
    raw = data.pop("discovered_outdoor_station", _MISSING)
    if raw is _MISSING or kind != GATEWAY_KIND_M22401:
        return
    if not isinstance(raw, Mapping):
        return
    station_id = str(raw.get("station_id") or "").strip()
    sip_domain = str(data.get("sip_domain") or "").strip()
    if not _STATION_ID_RE.fullmatch(station_id):
        return
    if sip_domain:
        address = f"sip:{station_id}@{sip_domain}"
    else:
        raw_address = str(raw.get("address") or "").strip()
        address_match = _SIP_ADDRESS_RE.fullmatch(raw_address)
        if address_match is None or address_match.group(1) != station_id:
            return
        address = f"sip:{station_id}@{address_match.group(2)}"
    name = str(raw.get("name") or f"Outdoor Station {station_id}").strip()
    candidate = {
        "name": name or f"Outdoor Station {station_id}",
        "address": address,
        "station_id": station_id,
        "body": "1",
    }
    raw_doors = data.get("doors")
    if raw_doors is None:
        doors: list[dict[str, object]] = []
    elif isinstance(raw_doors, list) and all(
        isinstance(door, Mapping) for door in raw_doors
    ):
        doors = [dict(door) for door in raw_doors]
    else:
        # An unexpected topology shape must not be rewritten destructively.
        return
    if any(
        str(door.get("station_id", "")).strip() == station_id
        or str(door.get("address", "")).strip() == address
        for door in doors
    ):
        return
    doors.append(candidate)
    data["doors"] = doors


def migrate_entry_data(
    data: Mapping[str, object], *, version: int, minor_version: int = 1
) -> dict[str, object]:
    """Return migrated data, or raise instead of guessing a gateway kind."""
    if version > TARGET_VERSION or (
        version == TARGET_VERSION and minor_version > TARGET_MINOR_VERSION
    ):
        raise MigrationError(
            f"entry version {version}.{minor_version} is newer than supported"
        )
    if version not in (1, TARGET_VERSION):
        raise MigrationError(f"unsupported entry version: {version}.{minor_version}")

    migrated = dict(data)
    kind = _resolve_kind(
        migrated, version=version, minor_version=minor_version
    )
    migrated[CONF_GATEWAY_KIND] = kind
    migrated.pop("device_type", None)
    if not migrated.get(CONF_PORTAL_URL):
        migrated[CONF_PORTAL_URL] = DEFAULT_PORTAL_URL
    if kind == GATEWAY_KIND_MRANGE:
        migrated.pop("gateway_client_type", None)
    else:
        migrated.pop("gateway_admin_password", None)
    _merge_discovered_door(migrated, kind)
    return migrated

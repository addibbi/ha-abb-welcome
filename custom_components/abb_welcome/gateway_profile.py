"""Gateway profiles and capability lookup.

Profiles are the single composition root for model-specific behavior.  Config
entries persist only the stable ``kind`` string; Python objects and adapter
instances stay in memory.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType
from typing import Any

GATEWAY_KIND_MRANGE = "mrange_ip_gateway"
GATEWAY_KIND_M22401 = "m22401_wifi_station"


class GatewayCapability(str, Enum):
    """Behavior that a gateway profile exposes to the integration."""

    ADMIN_CGI = "admin_cgi"
    PORTAL_PAIRING = "portal_pairing"
    CLOUD_EVENTS = "cloud_events"
    CLOUD_SCREENSHOTS = "cloud_screenshots"
    REDACT_CLOUD_IDENTIFIERS = "redact_cloud_identifiers"
    REALTIME_RING = "realtime_ring"
    VIDEO_STREAM = "video_stream"
    TALKBACK = "talkback"
    UNLOCK = "unlock"
    PICKUP_CONTROL = "pickup_control"
    DOOR_REFRESH = "door_refresh"
    INVITE_DOOR_DISCOVERY = "invite_door_discovery"
    ONVIF_BACKCHANNEL = "onvif_backchannel"


class UnlockAdapterType(str, Enum):
    """Profile-owned unlock strategy binding."""

    UNAVAILABLE = "unavailable"
    MRANGE_SIP = "mrange_sip"
    M22401_DIALOG = "m22401_dialog"


@dataclass(frozen=True, slots=True)
class PairingAdapter:
    """Pairing-flow policy owned by a gateway profile."""

    key: str
    config_step: str
    local_probe: str
    requires_admin_cgi: bool
    implicit_acl: bool
    enumerate_candidates: bool
    exclude_own_client: bool
    allows_empty_acl_doors: bool


@dataclass(frozen=True, slots=True)
class MediaProfile:
    """Model packet cadence; session crypto remains SDP-negotiated."""

    key: str
    audio_clock_rate: int
    samples_per_packet: int
    packets_per_second: int

    def __post_init__(self) -> None:
        if (
            self.audio_clock_rate <= 0
            or self.samples_per_packet <= 0
            or self.packets_per_second <= 0
            or self.samples_per_packet * self.packets_per_second
            != self.audio_clock_rate
        ):
            raise ValueError("media packet cadence must match its audio clock")


@dataclass(frozen=True, slots=True)
class DoorProviderFactory:
    """Create the profile-selected door topology provider."""

    learn_from_invite: bool = False

    def create(self, **kwargs: Any) -> Any:
        from .door_provider import DoorProvider

        return DoorProvider(**kwargs)


@dataclass(frozen=True, slots=True)
class GatewayRuntimeFactory:
    """Create an entry runtime with profile-owned transport bindings."""

    listener_port: int
    listener_transport: str
    create_legacy_sip_client: bool

    def create(
        self,
        *,
        profile: GatewayProfile,
        coordinator: Any,
        sip_client: Any | None,
    ) -> Any:
        from .gateway_runtime import GatewayRuntime, create_unlock_adapter

        return GatewayRuntime(
            profile=profile,
            coordinator=coordinator,
            unlock_adapter=create_unlock_adapter(profile),
            sip_client=sip_client,
        )


@dataclass(frozen=True, slots=True)
class GatewayProfile:
    """Immutable description of one supported gateway family."""

    kind: str
    name: str
    manufacturer: str
    model: str
    config_step: str
    capabilities: frozenset[GatewayCapability]
    platforms: tuple[str, ...]
    pairing_adapter: PairingAdapter
    runtime_factory: GatewayRuntimeFactory
    door_provider: DoorProviderFactory
    unlock_adapter: UnlockAdapterType
    media_profile: MediaProfile | None

    def __post_init__(self) -> None:
        if self.config_step != self.pairing_adapter.config_step:
            raise ValueError("profile and pairing config steps must match")
        if self.supports(
            GatewayCapability.INVITE_DOOR_DISCOVERY
        ) != self.door_provider.learn_from_invite:
            raise ValueError("door provider and discovery capability disagree")
        if self.supports(GatewayCapability.UNLOCK) == (
            self.unlock_adapter is UnlockAdapterType.UNAVAILABLE
        ):
            raise ValueError("unlock capability and adapter disagree")
        if self.supports(GatewayCapability.VIDEO_STREAM) != (
            self.media_profile is not None
        ):
            raise ValueError("video capability and media profile disagree")

    def supports(self, capability: GatewayCapability) -> bool:
        """Return whether this profile exposes ``capability``."""
        return capability in self.capabilities


_MRANGE_PROFILE = GatewayProfile(
    kind=GATEWAY_KIND_MRANGE,
    name="ABB Welcome Gateway",
    manufacturer="ABB / Busch-Jaeger",
    model="IP Gateway (MRANGE)",
    config_step="mrange",
    capabilities=frozenset(
        {
            GatewayCapability.ADMIN_CGI,
            GatewayCapability.PORTAL_PAIRING,
            GatewayCapability.CLOUD_EVENTS,
            GatewayCapability.CLOUD_SCREENSHOTS,
            GatewayCapability.REALTIME_RING,
            GatewayCapability.VIDEO_STREAM,
            GatewayCapability.TALKBACK,
            GatewayCapability.UNLOCK,
            GatewayCapability.PICKUP_CONTROL,
            GatewayCapability.DOOR_REFRESH,
        }
    ),
    platforms=(
        "binary_sensor",
        "button",
        "camera",
        "image",
        "event",
        "sensor",
        "switch",
    ),
    pairing_adapter=PairingAdapter(
        key="mrange_cgi",
        config_step="mrange",
        local_probe="https_admin",
        requires_admin_cgi=True,
        implicit_acl=False,
        enumerate_candidates=False,
        exclude_own_client=False,
        allows_empty_acl_doors=False,
    ),
    runtime_factory=GatewayRuntimeFactory(
        listener_port=5061,
        listener_transport="tls",
        create_legacy_sip_client=True,
    ),
    door_provider=DoorProviderFactory(learn_from_invite=False),
    unlock_adapter=UnlockAdapterType.MRANGE_SIP,
    media_profile=MediaProfile(
        key="mrange_h264_pcma",
        audio_clock_rate=8000,
        samples_per_packet=160,
        packets_per_second=50,
    ),
)

_M22401_PROFILE = GatewayProfile(
    kind=GATEWAY_KIND_M22401,
    name="ABB Welcome M22401-W",
    manufacturer="ABB / Busch-Jaeger",
    model="M22401-W Wi-Fi Indoor Station",
    config_step="m22401",
    capabilities=frozenset(
        {
            GatewayCapability.PORTAL_PAIRING,
            GatewayCapability.CLOUD_EVENTS,
            GatewayCapability.CLOUD_SCREENSHOTS,
            GatewayCapability.REDACT_CLOUD_IDENTIFIERS,
            GatewayCapability.REALTIME_RING,
            GatewayCapability.INVITE_DOOR_DISCOVERY,
        }
    ),
    platforms=(
        "binary_sensor",
        "button",
        "image",
        "event",
        "sensor",
    ),
    pairing_adapter=PairingAdapter(
        key="m22401_portal",
        config_step="m22401",
        local_probe="sip_tls",
        requires_admin_cgi=False,
        implicit_acl=True,
        enumerate_candidates=True,
        exclude_own_client=True,
        allows_empty_acl_doors=True,
    ),
    runtime_factory=GatewayRuntimeFactory(
        listener_port=5061,
        listener_transport="tls",
        create_legacy_sip_client=False,
    ),
    door_provider=DoorProviderFactory(learn_from_invite=True),
    unlock_adapter=UnlockAdapterType.UNAVAILABLE,
    media_profile=None,
)

GATEWAY_PROFILES: Mapping[str, GatewayProfile] = MappingProxyType(
    {
        _MRANGE_PROFILE.kind: _MRANGE_PROFILE,
        _M22401_PROFILE.kind: _M22401_PROFILE,
    }
)


def iter_gateway_profiles() -> tuple[GatewayProfile, ...]:
    """Return supported profiles in config-flow presentation order."""
    return tuple(GATEWAY_PROFILES.values())


def get_gateway_profile_for_step(step_id: str) -> GatewayProfile:
    """Resolve the profile that owns a config-flow step."""
    for profile in GATEWAY_PROFILES.values():
        if profile.config_step == step_id:
            return profile
    raise ValueError(f"Unsupported ABB Welcome config step: {step_id!r}")


def get_gateway_profile(kind: str) -> GatewayProfile:
    """Resolve a gateway profile or fail closed for an unknown kind."""
    try:
        return GATEWAY_PROFILES[kind]
    except (KeyError, TypeError) as err:
        raise ValueError(f"Unsupported ABB Welcome gateway kind: {kind!r}") from err


def resolve_gateway_kind(data: Mapping[str, object]) -> str:
    """Resolve the persisted kind, defaulting only truly legacy entries.

    Version-1 rankjie entries have no discriminator and are MRANGE entries.
    An explicit non-empty value is never silently reinterpreted.
    """
    raw_kind = data.get("gateway_kind")
    if raw_kind is None or raw_kind == "":
        return GATEWAY_KIND_MRANGE
    kind = str(raw_kind)
    get_gateway_profile(kind)
    return kind

"""Behavior contract for gateway profiles introduced by the PR1 refactor.

The module is loaded directly so these focused unit tests do not require a
Home Assistant installation. PR3 adds the M22401 media surface without
weakening the behavior-preserving MRANGE contract introduced in PR1.
"""

from __future__ import annotations

import importlib.util
import sys
from dataclasses import is_dataclass
from pathlib import Path

import pytest

_FILE = (
    Path(__file__).resolve().parent.parent
    / "custom_components"
    / "abb_welcome"
    / "gateway_profile.py"
)

_spec = importlib.util.spec_from_file_location("abb_gateway_profile", _FILE)
gateway_profile = importlib.util.module_from_spec(_spec)
# Register before exec so dataclass annotation resolution can find the module.
sys.modules["abb_gateway_profile"] = gateway_profile
_spec.loader.exec_module(gateway_profile)

MRANGE_KIND = "mrange_ip_gateway"
M22401_KIND = "m22401_wifi_station"


def test_registry_exposes_the_behavior_preserving_mrange_profile() -> None:
    profile = gateway_profile.get_gateway_profile(MRANGE_KIND)

    assert isinstance(profile, gateway_profile.GatewayProfile)
    assert is_dataclass(profile)
    assert profile.kind == MRANGE_KIND
    assert profile.name == "ABB Welcome Gateway"
    assert profile.manufacturer == "ABB / Busch-Jaeger"
    assert profile.model == "IP Gateway (MRANGE)"


def test_mrange_capabilities_are_nonempty_typed_and_immutable() -> None:
    profile = gateway_profile.get_gateway_profile(MRANGE_KIND)

    assert isinstance(profile.capabilities, frozenset)
    assert profile.capabilities
    assert all(
        isinstance(capability, gateway_profile.GatewayCapability)
        for capability in profile.capabilities
    )
    assert not hasattr(profile.capabilities, "add")


def test_m22401_profile_exposes_verified_runtime_capabilities() -> None:
    profile = gateway_profile.get_gateway_profile(M22401_KIND)

    assert profile.name == "ABB Welcome M22401-W"
    assert profile.manufacturer == "ABB / Busch-Jaeger"
    assert profile.model == "M22401-W Wi-Fi Indoor Station"
    assert profile.config_step == "m22401"
    assert profile.capabilities == frozenset(
        {
            gateway_profile.GatewayCapability.PORTAL_PAIRING,
            gateway_profile.GatewayCapability.CLOUD_EVENTS,
            gateway_profile.GatewayCapability.CLOUD_SCREENSHOTS,
            gateway_profile.GatewayCapability.REDACT_CLOUD_IDENTIFIERS,
            gateway_profile.GatewayCapability.REALTIME_RING,
            gateway_profile.GatewayCapability.VIDEO_STREAM,
            gateway_profile.GatewayCapability.TALKBACK,
            gateway_profile.GatewayCapability.ONVIF_BACKCHANNEL,
            gateway_profile.GatewayCapability.UNLOCK,
            gateway_profile.GatewayCapability.PICKUP_CONTROL,
            gateway_profile.GatewayCapability.INVITE_DOOR_DISCOVERY,
            gateway_profile.GatewayCapability.PANEL_AUDIO_DIAGNOSTIC,
        }
    )
    assert profile.platforms == (
        "binary_sensor",
        "button",
        "image",
        "event",
        "sensor",
        "camera",
        "switch",
    )


def test_config_flow_presentation_order_comes_from_the_registry() -> None:
    assert [
        (profile.kind, profile.config_step)
        for profile in gateway_profile.iter_gateway_profiles()
    ] == [(MRANGE_KIND, "mrange"), (M22401_KIND, "m22401")]


def test_profiles_declare_pairing_runtime_door_unlock_and_media_adapters() -> None:
    mrange = gateway_profile.get_gateway_profile(MRANGE_KIND)
    m22401 = gateway_profile.get_gateway_profile(M22401_KIND)

    assert isinstance(mrange.pairing_adapter, gateway_profile.PairingAdapter)
    assert isinstance(
        mrange.runtime_factory, gateway_profile.GatewayRuntimeFactory
    )
    assert isinstance(
        mrange.door_provider, gateway_profile.DoorProviderFactory
    )
    assert mrange.unlock_adapter is gateway_profile.UnlockAdapterType.MRANGE_SIP
    assert mrange.media_profile == gateway_profile.MediaProfile(
        key="mrange_h264_pcma",
        audio_clock_rate=8000,
        samples_per_packet=160,
        packets_per_second=50,
        video_wire_payload_aliases=frozenset({96}),
    )

    assert m22401.pairing_adapter.key == "m22401_portal"
    assert m22401.pairing_adapter.implicit_acl
    assert m22401.pairing_adapter.allows_empty_acl_doors
    assert m22401.door_provider.learn_from_invite
    assert not m22401.runtime_factory.create_legacy_sip_client
    assert (
        m22401.unlock_adapter
        is gateway_profile.UnlockAdapterType.M22401_DIALOG
    )
    assert m22401.runtime_factory.create_outbound_dialer
    assert m22401.media_profile == gateway_profile.MediaProfile(
        key="m22401_h264_pcma",
        audio_clock_rate=8000,
        samples_per_packet=80,
        packets_per_second=100,
        video_wire_payload_aliases=frozenset({96}),
        gate_until_sps=True,
        request_keyframes_until_sps=True,
    )

    assert mrange.media_profile.accepted_video_payload_types(102) == frozenset(
        {96, 102}
    )
    assert m22401.media_profile.accepted_video_payload_types(102) == frozenset(
        {96, 102}
    )


def test_supports_matches_capability_membership() -> None:
    profile = gateway_profile.get_gateway_profile(MRANGE_KIND)

    for capability in gateway_profile.GatewayCapability:
        assert profile.supports(capability) is (
            capability in profile.capabilities
        )


@pytest.mark.parametrize("kind", [MRANGE_KIND, M22401_KIND])
def test_both_media_profiles_expose_the_onvif_backchannel(kind: str) -> None:
    profile = gateway_profile.get_gateway_profile(kind)

    assert profile.supports(gateway_profile.GatewayCapability.TALKBACK)
    assert profile.supports(gateway_profile.GatewayCapability.ONVIF_BACKCHANNEL)


@pytest.mark.parametrize(
    "kind_data",
    [
        pytest.param({}, id="missing"),
        pytest.param({"gateway_kind": None}, id="none"),
        pytest.param({"gateway_kind": ""}, id="empty"),
    ],
)
def test_legacy_missing_or_empty_kind_resolves_to_mrange_without_mutation(
    kind_data: dict[str, object],
) -> None:
    data = {"gateway_ip": "192.0.2.10", **kind_data}
    before = dict(data)

    assert gateway_profile.resolve_gateway_kind(data) == MRANGE_KIND
    assert data == before


def test_explicit_known_kind_is_preserved_without_mutation() -> None:
    data = {"gateway_kind": MRANGE_KIND, "gateway_ip": "192.0.2.10"}
    before = dict(data)

    assert gateway_profile.resolve_gateway_kind(data) == MRANGE_KIND
    assert data == before


@pytest.mark.parametrize("kind", [None, "", "unknown_gateway"])
def test_direct_lookup_fails_closed_for_missing_or_unknown_kind(
    kind: str | None,
) -> None:
    with pytest.raises(ValueError):
        gateway_profile.get_gateway_profile(kind)


def test_unknown_explicit_kind_fails_closed() -> None:
    with pytest.raises(ValueError, match="unknown_gateway"):
        gateway_profile.resolve_gateway_kind({"gateway_kind": "unknown_gateway"})

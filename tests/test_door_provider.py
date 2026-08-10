"""Focused offline contract tests for SIP-learned door topology."""

from __future__ import annotations

import importlib.util
import sys
import types
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_PKG_DIR = (
    Path(__file__).resolve().parent.parent
    / "custom_components"
    / "abb_welcome"
)
_PKG_NAME = "_abb_door_provider_test"


def _load_module(name: str) -> types.ModuleType:
    """Load one integration module without importing its package entrypoint."""
    full_name = f"{_PKG_NAME}.{name}"
    module = sys.modules.get(full_name)
    if module is not None:
        return module

    spec = importlib.util.spec_from_file_location(
        full_name,
        _PKG_DIR / f"{name}.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[full_name] = module
    spec.loader.exec_module(module)
    return module


_package = types.ModuleType(_PKG_NAME)
_package.__path__ = [str(_PKG_DIR)]
sys.modules.setdefault(_PKG_NAME, _package)
gateway_profile = _load_module("gateway_profile")
door_provider = _load_module("door_provider")

M22401_KIND = gateway_profile.GATEWAY_KIND_M22401
MRANGE_KIND = gateway_profile.GATEWAY_KIND_MRANGE
DISCOVERY = gateway_profile.GatewayCapability.INVITE_DOOR_DISCOVERY

GATEWAY_IP = "192.0.2.10"
SIP_DOMAIN = "sip.example.invalid"
SIP_USERNAME = "ha-client"


class FakeConfigEntries:
    """Record config-entry persistence and mimic Home Assistant mutation."""

    def __init__(self, sequence: list[str]) -> None:
        self.sequence = sequence
        self.updates: list[dict[str, Any]] = []

    def async_update_entry(self, entry: Any, *, data: dict[str, Any]) -> None:
        self.sequence.append("persist")
        self.updates.append(data)
        entry.data = data


class FakeHass:
    def __init__(self, sequence: list[str]) -> None:
        self.config_entries = FakeConfigEntries(sequence)


class FakeCoordinator:
    def __init__(self, sequence: list[str]) -> None:
        self.sequence = sequence
        self.updates: list[list[dict[str, Any]]] = []

    def update_doors(self, doors: list[dict[str, Any]]) -> None:
        self.sequence.append("coordinator")
        self.updates.append(doors)


def _build_provider(
    kind: str = M22401_KIND,
    *,
    doors: list[dict[str, Any]] | None = None,
    gateway_ip: str = GATEWAY_IP,
    sip_domain: str = SIP_DOMAIN,
    on_changed: Callable[[str, int], None] | None = None,
) -> tuple[Any, Any, FakeHass, FakeCoordinator, list[str]]:
    sequence: list[str] = []
    entry = SimpleNamespace(
        data={
            "gateway_ip": gateway_ip,
            "sip_domain": sip_domain,
            "sip_username": SIP_USERNAME,
            "doors": list(doors or []),
        }
    )
    hass = FakeHass(sequence)
    coordinator = FakeCoordinator(sequence)
    provider = door_provider.DoorProvider(
        hass=hass,
        entry=entry,
        coordinator=coordinator,
        profile=gateway_profile.get_gateway_profile(kind),
        allowed_source_hosts=frozenset({gateway_ip}),
        on_changed=on_changed,
    )
    return provider, entry, hass, coordinator, sequence


def _call(
    call_id: str = "call-1",
    station_id: str = "100000001",
    *,
    source_host: str = GATEWAY_IP,
    caller_domain: str = SIP_DOMAIN,
    to_user: str = SIP_USERNAME,
    cseq: str = "1 INVITE",
    via_header: str = "SIP/2.0/TLS panel.invalid;branch=z9hG4bK-test",
) -> Any:
    return SimpleNamespace(
        call_id=call_id,
        caller_user=station_id,
        caller_uri=f"sip:{station_id}@{caller_domain};user=phone",
        to_header=f"<sip:{to_user}@{SIP_DOMAIN}>",
        via_header=via_header,
        cseq=cseq,
        source_host=source_host,
    )


def test_invite_discovery_capability_belongs_only_to_m22401() -> None:
    m22401 = gateway_profile.get_gateway_profile(M22401_KIND)
    mrange = gateway_profile.get_gateway_profile(MRANGE_KIND)

    assert m22401.supports(DISCOVERY)
    assert not mrange.supports(DISCOVERY)


def test_valid_gateway_invite_is_staged_without_persistence() -> None:
    provider, _entry, hass, coordinator, sequence = _build_provider()

    assert provider.stage_from_invite(_call())

    assert provider.doors == []
    assert provider.name_for("100000001") == "Outdoor Station 100000001"
    assert hass.config_entries.updates == []
    assert coordinator.updates == []
    assert sequence == []


def test_source_host_must_match_the_configured_gateway_exactly() -> None:
    provider, _entry, hass, coordinator, sequence = _build_provider()

    assert not provider.stage_from_invite(
        _call(source_host="192.0.2.11")
    )
    assert not provider.finish_call("call-1")
    assert hass.config_entries.updates == []
    assert coordinator.updates == []
    assert sequence == []


@pytest.mark.parametrize(
    "call",
    [
        pytest.param(_call(caller_domain="attacker.invalid"), id="from-domain"),
        pytest.param(_call(to_user="another-client"), id="to-user"),
        pytest.param(_call(cseq="1 MESSAGE"), id="cseq-method"),
        pytest.param(_call(cseq="0 INVITE"), id="cseq-zero"),
        pytest.param(_call(via_header=""), id="missing-via"),
    ],
)
def test_invite_must_belong_to_a_valid_dialog(call: Any) -> None:
    provider, _entry, hass, coordinator, sequence = _build_provider()

    assert not provider.stage_from_invite(call)
    assert not provider.finish_call(call.call_id)
    assert hass.config_entries.updates == []
    assert coordinator.updates == []
    assert sequence == []


@pytest.mark.parametrize(
    ("call_id", "station_id", "sip_domain"),
    [
        pytest.param("", "100000001", SIP_DOMAIN, id="missing-call-id"),
        pytest.param("call-1", "", SIP_DOMAIN, id="missing-station"),
        pytest.param(
            "call-1", "station with spaces", SIP_DOMAIN, id="invalid-station"
        ),
        pytest.param("call-1", "a" * 65, SIP_DOMAIN, id="station-too-long"),
        pytest.param("call-1", "100000001", "", id="missing-domain"),
    ],
)
def test_malformed_invite_candidates_are_discarded(
    call_id: str,
    station_id: str,
    sip_domain: str,
) -> None:
    provider, _entry, hass, coordinator, sequence = _build_provider(
        sip_domain=sip_domain
    )

    assert not provider.stage_from_invite(_call(call_id, station_id))
    assert not provider.finish_call(call_id)
    assert hass.config_entries.updates == []
    assert coordinator.updates == []
    assert sequence == []


def test_existing_door_is_not_staged_again() -> None:
    existing = {
        "name": "Front door",
        "address": f"sip:100000001@{SIP_DOMAIN}",
        "station_id": "100000001",
        "body": "1",
        "index": 0,
    }
    provider, _entry, hass, coordinator, sequence = _build_provider(
        doors=[existing]
    )

    assert not provider.stage_from_invite(_call())
    assert provider.doors == [existing]
    assert not provider.finish_call("call-1")
    assert hass.config_entries.updates == []
    assert coordinator.updates == []
    assert sequence == []


def test_finish_call_persists_normalized_door_once_and_notifies_immediately() -> None:
    sequence: list[str] = []
    callback_calls: list[tuple[str, int]] = []

    def on_changed(reason: str, count: int) -> None:
        sequence.append("callback")
        callback_calls.append((reason, count))

    provider, entry, hass, coordinator, provider_sequence = _build_provider(
        on_changed=on_changed
    )
    # Use the provider-owned sequence for every observable synchronous effect.
    sequence = provider_sequence

    assert provider.stage_from_invite(
        _call(call_id="call-1", station_id="100000001")
    )
    assert hass.config_entries.updates == []

    assert provider.finish_call("call-1")
    assert not provider.finish_call("call-1")

    learned = {
        "name": "Outdoor Station 100000001",
        "address": f"sip:100000001@{SIP_DOMAIN}",
        "station_id": "100000001",
        "body": "1",
    }
    assert "index" not in learned
    assert entry.data["doors"] == [learned]
    assert hass.config_entries.updates == [entry.data]
    assert coordinator.updates == [[learned]]
    assert callback_calls == [("invite_door_discovered", 1)]
    assert sequence == ["persist", "coordinator", "callback"]


@pytest.mark.parametrize("dedupe_field", ["station_id", "address"])
def test_door_added_during_call_is_deduplicated_before_persistence(
    dedupe_field: str,
) -> None:
    provider, entry, hass, coordinator, sequence = _build_provider()
    assert provider.stage_from_invite(_call())

    existing = {
        "name": "Door learned elsewhere",
        "address": f"sip:100000001@{SIP_DOMAIN}",
        "station_id": "100000001",
        "body": "1",
    }
    if dedupe_field == "station_id":
        existing["address"] = "sip:100000001@other.example.invalid"
    else:
        existing["station_id"] = "different-station"
    entry.data = {
        **entry.data,
        "doors": [existing],
    }

    assert not provider.finish_call("call-1")
    assert not provider.finish_call("call-1")
    assert hass.config_entries.updates == []
    assert coordinator.updates == []
    assert sequence == []


def test_mrange_profile_never_learns_a_door_from_invite() -> None:
    provider, _entry, hass, coordinator, sequence = _build_provider(MRANGE_KIND)

    assert not provider.stage_from_invite(_call())
    assert not provider.finish_call("call-1")
    assert hass.config_entries.updates == []
    assert coordinator.updates == []
    assert sequence == []


def test_finishing_an_unknown_call_is_a_noop() -> None:
    provider, entry, hass, coordinator, sequence = _build_provider()
    original_data = dict(entry.data)

    assert not provider.finish_call("unknown-call")

    assert entry.data == original_data
    assert hass.config_entries.updates == []
    assert coordinator.updates == []
    assert sequence == []

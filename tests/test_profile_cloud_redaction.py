"""Profile-aware cloud event redaction contracts for entity attributes."""

from __future__ import annotations

import sys
import types
from types import SimpleNamespace

import conftest
import pytest


def _load_entity_modules() -> dict[str, types.ModuleType]:
    """Load event/sensor platforms with the minimal offline HA surface."""
    original_install_stubs = conftest.install_stubs
    original_install_stubs()

    components = types.ModuleType("homeassistant.components")
    event_component = types.ModuleType("homeassistant.components.event")
    sensor_component = types.ModuleType("homeassistant.components.sensor")
    entity_platform = types.ModuleType("homeassistant.helpers.entity_platform")
    update_coordinator = types.ModuleType("homeassistant.helpers.update_coordinator")
    ha_const = types.ModuleType("homeassistant.const")

    class EventEntity:
        pass

    class SensorEntity:
        pass

    class SensorDeviceClass:
        ENUM = "enum"

    class EntityCategory:
        DIAGNOSTIC = "diagnostic"

    class DataUpdateCoordinator:
        def __class_getitem__(cls, _item):
            return cls

    event_component.EventEntity = EventEntity
    sensor_component.SensorEntity = SensorEntity
    sensor_component.SensorDeviceClass = SensorDeviceClass
    entity_platform.AddEntitiesCallback = object
    update_coordinator.DataUpdateCoordinator = DataUpdateCoordinator
    ha_const.EntityCategory = EntityCategory

    sys.modules["homeassistant.components"] = components
    sys.modules["homeassistant.components.event"] = event_component
    sys.modules["homeassistant.components.sensor"] = sensor_component
    sys.modules["homeassistant.helpers.entity_platform"] = entity_platform
    sys.modules["homeassistant.helpers.update_coordinator"] = update_coordinator
    sys.modules["homeassistant.const"] = ha_const

    core = sys.modules["homeassistant.core"]
    core.HomeAssistant = object

    conftest.install_stubs = lambda: None
    try:
        return conftest.load_modules(
            "const",
            "gateway_profile",
            "device",
            "coordinator",
            "event",
            "sensor",
        )
    finally:
        conftest.install_stubs = original_install_stubs


MODULES = _load_entity_modules()
CONST = MODULES["const"]
PROFILES = MODULES["gateway_profile"]
EVENT = MODULES["event"]
SENSOR = MODULES["sensor"]

_CLOUD_IDENTIFIERS = {"local_id", "sender", "belongs_to", "event_id"}
_COMMON_EVENT_FIELDS = {
    "event_type",
    "event_label",
    "station",
    "station_name",
    "station_id",
    "local_name",
    "timestamp",
}


def _cloud_event() -> SimpleNamespace:
    return SimpleNamespace(
        event_id="cloud-event-secret",
        event_type="ring",
        timestamp="2026-08-10T10:11:12Z",
        sender="cloud-sender-secret",
        belongs_to="cloud-parent-secret",
        image_data=b"image",
        payload_text="cloud-payload-secret",
        station_id="outdoor-7",
        local_id="cloud-local-secret",
        local_name="",
    )


def _coordinator(event: SimpleNamespace) -> SimpleNamespace:
    return SimpleNamespace(
        data=SimpleNamespace(
            events=[event],
            last_event=event,
            newest_event_id="",
        )
    )


@pytest.mark.parametrize(
    ("gateway_kind", "expect_cloud_identifiers"),
    [
        pytest.param(CONST.GATEWAY_KIND_MRANGE, True, id="mrange-compatible"),
        pytest.param(CONST.GATEWAY_KIND_M22401, False, id="m22401-redacted"),
    ],
)
def test_event_entity_redacts_cloud_identifiers_by_profile(
    gateway_kind: str,
    expect_cloud_identifiers: bool,
) -> None:
    event = _cloud_event()
    entity = EVENT.ABBWelcomeEventEntity(
        _coordinator(event),
        "gateway-uuid",
        [{"station_id": "outdoor-7", "name": "Front Door"}],
        PROFILES.get_gateway_profile(gateway_kind),
    )
    triggered: list[tuple[str, dict[str, object]]] = []
    entity._trigger_event = lambda event_type, data: triggered.append(
        (event_type, data)
    )

    entity._handle_update()

    assert len(triggered) == 1
    event_type, attributes = triggered[0]
    assert event_type == "ring"
    assert _COMMON_EVENT_FIELDS <= attributes.keys()
    assert attributes["station"] == "Front Door"
    assert attributes["timestamp"] == event.timestamp
    assert (_CLOUD_IDENTIFIERS <= attributes.keys()) is expect_cloud_identifiers
    assert "payload_text" not in attributes


@pytest.mark.parametrize(
    ("gateway_kind", "expect_cloud_details"),
    [
        pytest.param(CONST.GATEWAY_KIND_MRANGE, True, id="mrange-compatible"),
        pytest.param(CONST.GATEWAY_KIND_M22401, False, id="m22401-redacted"),
    ],
)
def test_last_event_sensor_redacts_identifiers_and_payload_by_profile(
    gateway_kind: str,
    expect_cloud_details: bool,
) -> None:
    event = _cloud_event()
    sensor = SENSOR.ABBWelcomeLastEventSensor(
        _coordinator(event),
        "gateway-uuid",
        [{"station_id": "outdoor-7", "name": "Front Door"}],
        PROFILES.get_gateway_profile(gateway_kind),
    )

    attributes = sensor.extra_state_attributes

    assert attributes is not None
    assert _COMMON_EVENT_FIELDS <= attributes.keys()
    assert attributes["station"] == "Front Door"
    assert attributes["timestamp"] == event.timestamp
    assert attributes["has_image"] is True
    assert attributes["image_bytes"] == len(event.image_data)
    assert ((_CLOUD_IDENTIFIERS | {"payload_text"}) <= attributes.keys()) is (
        expect_cloud_details
    )

"""Profile-aware cloud isolation and cached topology contracts."""

from __future__ import annotations

import logging
import sys
import types
from types import SimpleNamespace
from typing import Any

import conftest
import pytest


def _load_cloud_modules() -> dict[str, types.ModuleType]:
    """Load cloud entities with the minimal offline Home Assistant surface."""
    original_install_stubs = conftest.install_stubs
    original_install_stubs()

    components = sys.modules.setdefault(
        "homeassistant.components", types.ModuleType("homeassistant.components")
    )
    image_component = types.ModuleType("homeassistant.components.image")
    entity_platform = types.ModuleType("homeassistant.helpers.entity_platform")
    update_coordinator = sys.modules.get(
        "homeassistant.helpers.update_coordinator"
    ) or types.ModuleType("homeassistant.helpers.update_coordinator")

    class ImageEntity:
        def __init__(self, hass: object | None = None) -> None:
            self.hass = hass

    class DataUpdateCoordinator:
        def __class_getitem__(cls, _item: object) -> type[DataUpdateCoordinator]:
            return cls

        def __init__(self, hass: object, *_args: object, **_kwargs: object) -> None:
            self.hass = hass
            self.data = None

        def async_set_updated_data(self, data: object) -> None:
            self.data = data

    image_component.ImageEntity = ImageEntity
    entity_platform.AddEntitiesCallback = object
    if not hasattr(update_coordinator, "DataUpdateCoordinator"):
        update_coordinator.DataUpdateCoordinator = DataUpdateCoordinator

    components.image = image_component
    sys.modules["homeassistant.components.image"] = image_component
    sys.modules["homeassistant.helpers.entity_platform"] = entity_platform
    sys.modules["homeassistant.helpers.update_coordinator"] = update_coordinator

    core = sys.modules["homeassistant.core"]
    core.HomeAssistant = object

    conftest.install_stubs = lambda: None
    try:
        return conftest.load_modules(
            "const",
            "gateway_profile",
            "device",
            "coordinator",
            "image",
        )
    finally:
        conftest.install_stubs = original_install_stubs


MODULES = _load_cloud_modules()
CONST = MODULES["const"]
PROFILES = MODULES["gateway_profile"]
COORDINATOR = MODULES["coordinator"]
IMAGE = MODULES["image"]


@pytest.mark.parametrize(
    ("gateway_kind", "expect_identifier"),
    [
        pytest.param(CONST.GATEWAY_KIND_MRANGE, True, id="mrange-compatible"),
        pytest.param(CONST.GATEWAY_KIND_M22401, False, id="m22401-redacted"),
    ],
)
def test_screenshot_image_redacts_cloud_event_identifier_by_profile(
    gateway_kind: str,
    expect_identifier: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """M22401 must not expose or log portal IDs; MRANGE stays compatible."""
    secret_event_id = "cloud-event-secret-9a77"
    event = COORDINATOR.IntercomEvent(
        event_id=secret_event_id,
        event_type="screenshot",
        timestamp="2026-08-10T10:11:12Z",
        sender="cloud-sender-secret",
        image_data=b"jpeg",
    )
    coordinator = SimpleNamespace(
        data=COORDINATOR.ABBWelcomeData(
            events=[event],
            latest_screenshot=b"jpeg",
            latest_screenshot_event_id=secret_event_id,
        )
    )
    entity = IMAGE.ABBWelcomeScreenshotImage(
        object(),
        coordinator,
        "gateway-uuid",
        PROFILES.get_gateway_profile(gateway_kind),
    )

    with caplog.at_level(logging.INFO, logger=IMAGE.__name__):
        entity._sync_from_coordinator()

    attributes = entity.extra_state_attributes
    messages = "\n".join(record.getMessage() for record in caplog.records)
    assert (attributes.get("event_id") == secret_event_id) is expect_identifier
    assert (secret_event_id in messages) is expect_identifier


class _Response:
    def __init__(self, events: list[dict[str, Any]]) -> None:
        self._events = events

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict[str, list[dict[str, Any]]]:
        return {"events": self._events}


class _Session:
    def __init__(self, events: list[dict[str, Any]]) -> None:
        self._response = _Response(events)

    def get(self, *_args: object, **_kwargs: object) -> _Response:
        return self._response

    def close(self) -> None:
        return None


def _bare_coordinator(events: list[dict[str, Any]]) -> Any:
    """Construct a coordinator without relying on the HA base-class stub."""
    coordinator = object.__new__(COORDINATOR.ABBWelcomeCoordinator)
    coordinator._has_certs = True
    coordinator._retry_not_before = 0.0
    coordinator._failure_count = 0
    coordinator._portal_url = "https://portal.invalid"
    coordinator._newest_id = ""
    coordinator._gateway_uuid = "gateway-a"
    coordinator._own_portal_uuid = "client-a"
    coordinator._station_names = {}
    coordinator._data = COORDINATOR.ABBWelcomeData()
    coordinator._make_session = lambda: (_Session(events), [])
    coordinator._cleanup = lambda _paths: None
    return coordinator


def test_coordinator_filters_other_entry_routes_but_accepts_legacy_envelopes() -> None:
    """Account-wide history must not leak explicitly foreign routed events."""
    events = [
        {
            "id": "foreign-event",
            "type": "com.abb.ispf.event.welcome.ring",
            "timestamp": "2026-08-10T10:12:00Z",
            "source": "gateway-b",
            "destination": ["client-b"],
            "sender": "gateway-b",
        },
        {
            "id": "own-event",
            "type": "com.abb.ispf.event.welcome.ring",
            "timestamp": "2026-08-10T10:11:00Z",
            "source": "gateway-a",
            "destination": ["client-a"],
            "sender": "gateway-a",
        },
        {
            "id": "legacy-unrouted-event",
            "type": "com.abb.ispf.event.welcome.door-open",
            "timestamp": "2026-08-10T10:10:00Z",
            "sender": "legacy-gateway",
        },
    ]
    coordinator = _bare_coordinator(events)

    data = coordinator.poll_events()

    assert [event.event_id for event in data.events] == [
        "own-event",
        "legacy-unrouted-event",
    ]


def test_update_doors_relabels_all_cached_event_views() -> None:
    """A learned door name must update every already-cached event projection."""
    event = COORDINATOR.IntercomEvent(
        event_id="event",
        event_type="ring",
        timestamp="2026-08-10T10:10:00Z",
        sender="gateway",
        station_id="outdoor-7",
        local_name="Old Name",
    )
    last_event = COORDINATOR.IntercomEvent(
        event_id="last-event",
        event_type="door-open",
        timestamp="2026-08-10T10:09:00Z",
        sender="gateway",
        station_id="outdoor-7",
        local_name="Old Name",
    )
    screenshot = COORDINATOR.IntercomEvent(
        event_id="screenshot",
        event_type="screenshot",
        timestamp="2026-08-10T10:08:00Z",
        sender="gateway",
        station_id="outdoor-7",
        local_name="Old Name",
        image_data=b"jpeg",
    )
    data = COORDINATOR.ABBWelcomeData(
        events=[event],
        last_event=last_event,
        latest_screenshots_by_station={"outdoor-7": screenshot},
    )
    coordinator = object.__new__(COORDINATOR.ABBWelcomeCoordinator)
    coordinator._station_names = {"outdoor-7": "Old Name"}
    coordinator.data = data
    published: list[object] = []
    coordinator.async_set_updated_data = published.append

    coordinator.update_doors([{"station_id": "outdoor-7", "name": "Front Gate"}])

    assert coordinator._station_names == {"outdoor-7": "Front Gate"}
    assert event.local_name == "Front Gate"
    assert last_event.local_name == "Front Gate"
    assert screenshot.local_name == "Front Gate"
    assert published == [data]

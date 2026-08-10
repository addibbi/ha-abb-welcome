"""Talkback service target resolution across entries and leases."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import types
from types import SimpleNamespace

import pytest
from conftest import PACKAGE_ROOT, install_stubs, load_modules

SHARED = load_modules("const", "gateway_profile", "gateway_runtime")
CONST = SHARED["const"]
PROFILE = SHARED["gateway_profile"]
RUNTIME = SHARED["gateway_runtime"]


def _module(name: str, **attrs: object) -> types.ModuleType:
    module = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    return module


class _HomeAssistantError(Exception):
    pass


def _load_integration_init() -> types.ModuleType:
    """Import the real integration module with isolated HA/local stubs."""
    install_stubs()
    package_name = "abb_welcome_talkback_resolver_contract"
    path = PACKAGE_ROOT / "__init__.py"
    spec = importlib.util.spec_from_file_location(
        package_name,
        path,
        submodule_search_locations=[str(PACKAGE_ROOT)],
    )
    assert spec is not None and spec.loader is not None
    integration = importlib.util.module_from_spec(spec)

    local_modules = {
        package_name: integration,
        f"{package_name}.const": CONST,
        f"{package_name}.coordinator": _module(
            f"{package_name}.coordinator", ABBWelcomeCoordinator=object
        ),
        f"{package_name}.door_provider": _module(
            f"{package_name}.door_provider", DoorProvider=object
        ),
        f"{package_name}.gateway_profile": PROFILE,
        f"{package_name}.gateway_runtime": RUNTIME,
        f"{package_name}.migration": _module(
            f"{package_name}.migration",
            TARGET_MINOR_VERSION=2,
            TARGET_VERSION=2,
            MigrationError=ValueError,
            migrate_entry_data=lambda data, **_kwargs: dict(data),
        ),
        f"{package_name}.rtsp_proxy": _module(
            f"{package_name}.rtsp_proxy", RtspTcpProxy=object
        ),
        f"{package_name}.sip_client": _module(
            f"{package_name}.sip_client", SIPClient=object
        ),
        f"{package_name}.sip_listener": _module(
            f"{package_name}.sip_listener",
            IncomingCall=object,
            SipListener=object,
        ),
        f"{package_name}.streaming_state": _module(
            f"{package_name}.streaming_state",
            ARM_REASON_MANUAL="manual",
            ARM_REASON_RING="ring",
            MANUAL_ARM_SECONDS=60,
            RING_ARM_SECONDS=60,
            arm=lambda *_args, **_kwargs: None,
            disarm=lambda *_args, **_kwargs: None,
            is_pickup_allowed=lambda *_args, **_kwargs: False,
            release_manual_arm=lambda *_args, **_kwargs: False,
            set_pickup_allowed=lambda *_args, **_kwargs: None,
        ),
        f"{package_name}.text": _module(
            f"{package_name}.text",
            decode_gateway_text=lambda value: str(value),
            repair_utf8_mojibake=lambda value: value,
        ),
    }
    voluptuous = _module(
        "voluptuous",
        Schema=lambda value: value,
        Optional=lambda key, **_kwargs: key,
        Required=lambda key, **_kwargs: key,
        Any=lambda *values: values[0],
        All=lambda *values: values[0],
        Coerce=lambda value: value,
        Range=lambda **_kwargs: object(),
    )
    dependency_modules = {
        "voluptuous": voluptuous,
        "homeassistant.config_entries": _module(
            "homeassistant.config_entries", ConfigEntry=object
        ),
        "homeassistant.const": _module(
            "homeassistant.const", Platform=object
        ),
        "homeassistant.core": _module(
            "homeassistant.core",
            HomeAssistant=object,
            ServiceCall=object,
            callback=lambda function: function,
        ),
        "homeassistant.exceptions": _module(
            "homeassistant.exceptions", HomeAssistantError=_HomeAssistantError
        ),
        "homeassistant.helpers.event": _module(
            "homeassistant.helpers.event",
            async_track_time_interval=lambda *_args, **_kwargs: None,
        ),
        "homeassistant.helpers.start": _module(
            "homeassistant.helpers.start",
            async_at_start=lambda *_args, **_kwargs: None,
        ),
    }

    replacements = {**local_modules, **dependency_modules}
    previous = {name: sys.modules.get(name) for name in replacements}
    sys.modules.update(replacements)
    try:
        spec.loader.exec_module(integration)
    finally:
        for name, old_module in previous.items():
            if old_module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old_module
    return integration


INTEGRATION = _load_integration_init()


class _Camera:
    def __init__(
        self,
        entity_id: str,
        *,
        ready: bool = False,
        owner: str | None = None,
    ) -> None:
        self.entity_id = entity_id
        self.talkback_ready = ready
        self._lease = RUNTIME.TalkbackLease()
        self.start_calls = 0
        if owner is not None:
            self._lease.acquire(self, owner)

    @property
    def talkback_owned(self) -> bool:
        return self._lease.held_by(self)

    @property
    def talkback_owner(self) -> str:
        return self._lease.owner_for(self)

    async def async_talkback_start(self, _session_id: str) -> dict[str, bool]:
        self.start_calls += 1
        return {"active": True}


class _Services:
    def __init__(self) -> None:
        self.handlers: dict[tuple[str, str], object] = {}

    def has_service(self, domain: str, service: str) -> bool:
        return (domain, service) in self.handlers

    def async_register(
        self,
        domain: str,
        service: str,
        handler: object,
        **_kwargs: object,
    ) -> None:
        self.handlers[(domain, service)] = handler


def _hass(*cameras: _Camera) -> SimpleNamespace:
    entries = {
        f"entry-{index}": {
            "camera_entities_by_entity_id": {camera.entity_id: camera}
        }
        for index, camera in enumerate(cameras)
    }
    return SimpleNamespace(
        data={CONST.DOMAIN: entries},
        services=_Services(),
    )


def _call(**data: object) -> SimpleNamespace:
    return SimpleNamespace(data=data)


def test_multiple_explicit_entities_are_rejected_before_any_start() -> None:
    first = _Camera("camera.front")
    second = _Camera("camera.back")
    hass = _hass(first, second)
    INTEGRATION._async_register_services(hass)
    handler = hass.services.handlers[
        (CONST.DOMAIN, INTEGRATION.SERVICE_TALK_START)
    ]

    with pytest.raises(_HomeAssistantError, match="exactly one"):
        asyncio.run(
            handler(
                _call(
                    entity_id=[first.entity_id, second.entity_id],
                    talkback_session_id="card-session",
                )
            )
        )

    assert first.start_calls == 0
    assert second.start_calls == 0


def test_no_target_prefers_unique_lease_holder_even_for_legacy_empty_owner() -> None:
    legacy_holder = _Camera("camera.front", owner="")
    ready_other = _Camera("camera.back", ready=True)

    resolved = INTEGRATION._cameras_for_talk_service(
        _hass(legacy_holder, ready_other), _call()
    )

    assert resolved == [legacy_holder]
    assert legacy_holder.talkback_owned
    assert legacy_holder.talkback_owner == ""


def test_no_target_falls_back_to_unique_ready_camera() -> None:
    idle = _Camera("camera.front")
    ready = _Camera("camera.back", ready=True)

    assert INTEGRATION._cameras_for_talk_service(
        _hass(idle, ready), _call()
    ) == [ready]


@pytest.mark.parametrize(
    "cameras",
    [
        (
            _Camera("camera.front", owner="first"),
            _Camera("camera.back", owner="second"),
        ),
        (
            _Camera("camera.front", ready=True),
            _Camera("camera.back", ready=True),
        ),
        (_Camera("camera.front"), _Camera("camera.back")),
    ],
    ids=("multiple-holders", "multiple-ready", "ambiguous-candidates"),
)
def test_no_target_rejects_every_ambiguous_candidate_set(
    cameras: tuple[_Camera, _Camera],
) -> None:
    with pytest.raises(_HomeAssistantError, match="exactly one"):
        INTEGRATION._cameras_for_talk_service(_hass(*cameras), _call())


def test_pcm_service_rejects_a_watchdog_expired_owner() -> None:
    class _ExpiredCamera(_Camera):
        async def async_talkback_pcm16le(
            self,
            _pcm: bytes,
            _session_id: str,
        ) -> dict[str, object]:
            return {
                "ignored": True,
                "ignore_reason": "talkback_not_started",
            }

    camera = _ExpiredCamera("camera.front", ready=True)
    hass = _hass(camera)
    INTEGRATION._async_register_services(hass)
    handler = hass.services.handlers[
        (CONST.DOMAIN, INTEGRATION.SERVICE_TALK_PCM16LE)
    ]

    with pytest.raises(_HomeAssistantError, match="no longer active"):
        asyncio.run(
            handler(
                _call(
                    entity_id=camera.entity_id,
                    talkback_session_id="expired-card-session",
                    pcm16le="AAAAAA==",
                )
            )
        )

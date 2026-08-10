"""Offline integration contracts for the PR4 M22401 unlock composition root."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import types
from enum import Enum
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar

from conftest import PACKAGE_ROOT, install_stubs, load_modules


def _module(name: str, **attrs: object) -> types.ModuleType:
    module = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    return module


def _load_isolated_module(
    package_name: str,
    module_name: str,
    local_modules: dict[str, types.ModuleType],
    dependency_modules: dict[str, types.ModuleType],
) -> types.ModuleType:
    package = _module(package_name)
    package.__path__ = [str(PACKAGE_ROOT)]
    modules = {
        package_name: package,
        **dependency_modules,
        **local_modules,
    }
    previous = {name: sys.modules.get(name) for name in modules}
    sys.modules.update(modules)
    full_name = f"{package_name}.{module_name}"
    try:
        spec = importlib.util.spec_from_file_location(
            full_name,
            Path(PACKAGE_ROOT) / f"{module_name}.py",
        )
        assert spec is not None and spec.loader is not None
        loaded = importlib.util.module_from_spec(spec)
        sys.modules[full_name] = loaded
        spec.loader.exec_module(loaded)
        return loaded
    finally:
        sys.modules.pop(full_name, None)
        for name, old_module in previous.items():
            if old_module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old_module


def test_m22401_unlock_is_profile_owned_and_not_an_mrange_option() -> None:
    modules = load_modules("config_flow", "const", "gateway_profile")
    config_flow = modules["config_flow"]
    const = modules["const"]
    profiles = modules["gateway_profile"]
    profile = profiles.get_gateway_profile(const.GATEWAY_KIND_M22401)

    assert profile.supports(profiles.GatewayCapability.UNLOCK)
    assert profile.unlock_adapter is profiles.UnlockAdapterType.M22401_DIALOG

    entry = SimpleNamespace(
        data={const.CONF_GATEWAY_KIND: const.GATEWAY_KIND_M22401},
        options={},
    )
    flow = config_flow.ABBWelcomeOptionsFlow(entry)
    flow.async_show_form = lambda *, step_id, data_schema: {
        "step_id": step_id,
        "data_schema": data_schema,
    }

    result = asyncio.run(flow.async_step_init())
    schema = getattr(result["data_schema"], "schema", result["data_schema"])

    assert const.CONF_UNLOCK_STRATEGY not in schema

    mrange_entry = SimpleNamespace(
        data={const.CONF_GATEWAY_KIND: const.GATEWAY_KIND_MRANGE},
        options={},
    )
    mrange_flow = config_flow.ABBWelcomeOptionsFlow(mrange_entry)
    mrange_flow.async_show_form = flow.async_show_form
    mrange_result = asyncio.run(mrange_flow.async_step_init())
    mrange_schema = getattr(
        mrange_result["data_schema"],
        "schema",
        mrange_result["data_schema"],
    )

    assert const.CONF_UNLOCK_STRATEGY in mrange_schema


def _load_integration_for_setup_contract() -> types.ModuleType:
    install_stubs()

    class Platform(str, Enum):
        BUTTON = "button"
        CAMERA = "camera"

    class GatewayCapability(str, Enum):
        CLOUD_EVENTS = "cloud_events"
        REALTIME_RING = "realtime_ring"
        VIDEO_STREAM = "video_stream"
        UNLOCK = "unlock"
        PICKUP_CONTROL = "pickup_control"
        PANEL_AUDIO_DIAGNOSTIC = "panel_audio_diagnostic"

    package_name = "abb_welcome_pr4_setup_contract"
    const_values = {
        "CONF_ALLOW_PICKUP": "allow_pickup",
        "CONF_LAN_RTSP_HOST": "lan_rtsp_host",
        "CONF_LAN_RTSP_PORT": "lan_rtsp_port",
        "CONF_PANEL_AUDIO": "panel_audio",
        "CONF_UNLOCK_STRATEGY": "unlock_strategy",
        "DEFAULT_ALLOW_PICKUP": False,
        "DEFAULT_LAN_RTSP_BIND_HOST": "127.0.0.1",
        "DEFAULT_LAN_RTSP_PORT": 8554,
        "DEFAULT_LAN_RTSP_PORT_PICK_ATTEMPTS": 10,
        "DEFAULT_UNLOCK_STRATEGY": "hybrid",
        "DOMAIN": "abb_welcome",
        "EVENT_DISCOVERY_CHANGED": "abb_welcome_discovery_changed",
        "GO2RTC_RTSP_HOST": "127.0.0.1",
        "GO2RTC_RTSP_PORT": 8554,
    }
    local_modules = {
        f"{package_name}.const": _module(
            f"{package_name}.const", **const_values
        ),
        f"{package_name}.coordinator": _module(
            f"{package_name}.coordinator", ABBWelcomeCoordinator=object
        ),
        f"{package_name}.door_provider": _module(
            f"{package_name}.door_provider", DoorProvider=object
        ),
        f"{package_name}.gateway_profile": _module(
            f"{package_name}.gateway_profile",
            GatewayCapability=GatewayCapability,
            GatewayProfile=object,
            get_gateway_profile=lambda _kind: None,
            resolve_gateway_kind=lambda _data: "m22401_wifi_station",
        ),
        f"{package_name}.gateway_runtime": _module(
            f"{package_name}.gateway_runtime", GatewayRuntime=object
        ),
        f"{package_name}.intercom_dialer": _module(
            f"{package_name}.intercom_dialer", IntercomDialer=object
        ),
        f"{package_name}.migration": _module(
            f"{package_name}.migration",
            TARGET_MINOR_VERSION=2,
            TARGET_VERSION=2,
            MigrationError=ValueError,
            migrate_entry_data=lambda data, **_kwargs: data,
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
            decode_gateway_text=lambda value: value,
            repair_utf8_mojibake=lambda value: value,
        ),
    }

    core = sys.modules["homeassistant.core"]
    core.HomeAssistant = object
    core.ServiceCall = object
    exceptions = _module(
        "homeassistant.exceptions", HomeAssistantError=RuntimeError
    )
    ha_const = _module("homeassistant.const", Platform=Platform)
    event = _module(
        "homeassistant.helpers.event",
        async_track_time_interval=lambda *_args, **_kwargs: (lambda: None),
    )
    start = _module(
        "homeassistant.helpers.start",
        async_at_start=lambda *_args, **_kwargs: (lambda: None),
    )
    return _load_isolated_module(
        package_name,
        "__init__",
        local_modules,
        {
            "homeassistant.const": ha_const,
            "homeassistant.exceptions": exceptions,
            "homeassistant.helpers.event": event,
            "homeassistant.helpers.start": start,
        },
    )


def test_setup_owns_one_dialer_before_platforms_and_registers_cleanup() -> None:
    integration = _load_integration_for_setup_contract()
    events: list[str] = []

    class Dialer:
        instances: ClassVar[list[Dialer]] = []

        def __init__(self, **kwargs: object) -> None:
            self.kwargs = kwargs
            self.close_calls = 0
            self.instances.append(self)
            events.append("dialer-created")

        async def close(self) -> None:
            self.close_calls += 1

    class Runtime:
        def __init__(self) -> None:
            self.intercom_dialer = None
            self.door_provider = None

    runtime = Runtime()

    class RuntimeFactory:
        create_legacy_sip_client = False
        listener_port = 5061
        listener_transport = "tls"

        @staticmethod
        def create(**_kwargs: object) -> Runtime:
            return runtime

        @staticmethod
        def create_intercom_dialer(**kwargs: object) -> Dialer:
            return Dialer(**kwargs)

    class DoorProviderFactory:
        learn_from_invite = False

        @staticmethod
        def create(**_kwargs: object) -> object:
            return object()

    class Profile:
        platforms = ("button", "camera")
        runtime_factory = RuntimeFactory()
        door_provider = DoorProviderFactory()
        media_profile = object()

        @staticmethod
        def supports(capability: object) -> bool:
            return capability is integration.GatewayCapability.UNLOCK

    class Coordinator:
        has_certs = False

        def __init__(self, _hass: object, _entry: object) -> None:
            pass

    unload_callbacks: list[Any] = []
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={
            "gateway_ip": "192.0.2.20",
            "gateway_kind": "m22401_wifi_station",
            "sip_username": "client",
            "sip_password": "secret",
            "sip_domain": "example.invalid",
            "doors": [],
        },
        options={},
        async_on_unload=unload_callbacks.append,
        add_update_listener=lambda _listener: (lambda: None),
    )

    class ConfigEntries:
        async def async_forward_entry_setups(
            self, _entry: object, _platforms: object
        ) -> None:
            events.append("platforms-forwarded")
            data = hass.data[integration.DOMAIN][entry.entry_id]
            assert data["intercom_dialer"] is Dialer.instances[0]
            assert runtime.intercom_dialer is Dialer.instances[0]

    hass = SimpleNamespace(
        data={},
        config_entries=ConfigEntries(),
        bus=SimpleNamespace(async_fire=lambda *_args, **_kwargs: None),
    )
    integration.get_gateway_profile = lambda _kind: Profile()
    integration.ABBWelcomeCoordinator = Coordinator
    integration._repair_entry_door_names = lambda *_args: None

    async def _no_refresh(*_args: object, **_kwargs: object) -> None:
        return None

    integration._async_refresh_doors_for_entry = _no_refresh
    integration._fire_discovery_changed = lambda *_args, **_kwargs: None
    integration._async_register_services = lambda *_args, **_kwargs: None

    assert asyncio.run(integration.async_setup_entry(hass, entry)) is True
    assert len(Dialer.instances) == 1
    assert events == ["dialer-created", "platforms-forwarded"]

    async def _run_unload_callbacks() -> None:
        for callback in unload_callbacks:
            result = callback()
            if hasattr(result, "__await__"):
                await result

    asyncio.run(_run_unload_callbacks())
    assert Dialer.instances[0].close_calls == 1


class _CameraBase:
    def async_write_ha_state(self) -> None:
        return None


class _CameraCapabilities:
    def __init__(self, **kwargs: object) -> None:
        self.kwargs = kwargs


class _Door:
    def __init__(self, name: str, address: str, station_id: str = "") -> None:
        self.name = name
        self.address = address
        self.station_id = station_id


class _StreamSession:
    def __init__(self, **kwargs: object) -> None:
        self.kwargs = kwargs
        self.active = False
        self.video_codec = "H264/90000"
        self.video_fmtp = None
        self.talkback_ready = False


class _RtspServer:
    port = 0
    session_count = 0
    url = ""

    def __init__(self, **_kwargs: object) -> None:
        pass


def _load_camera_for_reuse_contract() -> types.ModuleType:
    install_stubs()
    core = sys.modules["homeassistant.core"]
    core.HomeAssistant = object

    class GatewayCapability(str, Enum):
        VIDEO_STREAM = "video_stream"
        ONVIF_BACKCHANNEL = "onvif_backchannel"
        PANEL_AUDIO_DIAGNOSTIC = "panel_audio_diagnostic"
        REDACT_CLOUD_IDENTIFIERS = "redact_cloud_identifiers"

    package_name = "abb_welcome_pr4_camera_contract"
    local_modules = {
        f"{package_name}.const": _module(
            f"{package_name}.const",
            CONF_PANEL_AUDIO="panel_audio",
            DEFAULT_PANEL_AUDIO=True,
            DOMAIN="abb_welcome",
            GO2RTC_RTSP_HOST="127.0.0.1",
            GO2RTC_RTSP_PORT=8554,
        ),
        f"{package_name}.device": _module(
            f"{package_name}.device",
            gateway_device_info=lambda *_args, **_kwargs: {},
        ),
        f"{package_name}.gateway_profile": _module(
            f"{package_name}.gateway_profile",
            GatewayCapability=GatewayCapability,
            GatewayProfile=object,
            MediaProfile=object,
        ),
        f"{package_name}.gateway_runtime": _module(
            f"{package_name}.gateway_runtime",
            GatewayRuntime=object,
            TalkbackLease=object,
        ),
        f"{package_name}.intercom_dialer": _module(
            f"{package_name}.intercom_dialer",
            Door=_Door,
            IntercomDialer=object,
        ),
        f"{package_name}.media_pipeline": _module(
            f"{package_name}.media_pipeline", StreamSession=_StreamSession
        ),
        f"{package_name}.rtsp_server": _module(
            f"{package_name}.rtsp_server",
            AUDIO_RTP_CHANNEL=2,
            VIDEO_RTP_CHANNEL=0,
            RtspServer=_RtspServer,
            RtspSession=object,
        ),
        f"{package_name}.streaming_state": _module(
            f"{package_name}.streaming_state",
            get_state=lambda *_args, **_kwargs: SimpleNamespace(
                armed=False, target_station_id=""
            ),
            is_armed=lambda *_args, **_kwargs: False,
            is_pickup_allowed=lambda *_args, **_kwargs: False,
            is_stream_allowed=lambda *_args, **_kwargs: False,
            signal_armed_changed=lambda *_args, **_kwargs: "signal",
        ),
    }

    class Message:
        def __init__(self, *args: object, **kwargs: object) -> None:
            self.args = args
            self.kwargs = kwargs

    dependencies = {
        "aiohttp": _module(
            "aiohttp",
            ClientError=RuntimeError,
            ClientSession=object,
            ClientTimeout=lambda **_kwargs: object(),
        ),
        "go2rtc_client": _module("go2rtc_client"),
        "go2rtc_client.ws": _module(
            "go2rtc_client.ws",
            Go2RtcWsClient=object,
            WebRTCAnswer=Message,
            WebRTCCandidate=Message,
            WebRTCOffer=Message,
            WsError=RuntimeError,
        ),
        "webrtc_models": _module(
            "webrtc_models", RTCIceCandidateInit=Message
        ),
        "homeassistant.components": _module("homeassistant.components"),
        "homeassistant.components.camera": _module(
            "homeassistant.components.camera",
            Camera=_CameraBase,
            CameraCapabilities=_CameraCapabilities,
            CameraEntityFeature=SimpleNamespace(STREAM=1),
            StreamType=SimpleNamespace(WEB_RTC="web_rtc"),
            WebRTCAnswer=Message,
            WebRTCCandidate=Message,
            WebRTCError=RuntimeError,
            WebRTCSendMessage=object,
        ),
        "homeassistant.helpers.aiohttp_client": _module(
            "homeassistant.helpers.aiohttp_client",
            async_get_clientsession=lambda *_args, **_kwargs: None,
        ),
        "homeassistant.helpers.dispatcher": _module(
            "homeassistant.helpers.dispatcher",
            async_dispatcher_connect=lambda *_args, **_kwargs: (lambda: None),
        ),
        "homeassistant.helpers.entity_platform": _module(
            "homeassistant.helpers.entity_platform", AddEntitiesCallback=object
        ),
    }
    return _load_isolated_module(
        package_name, "camera", local_modules, dependencies
    )


def test_camera_reuses_entry_scoped_dialer_without_owning_its_cleanup() -> None:
    camera = _load_camera_for_reuse_contract()

    class ForbiddenDialer:
        def __init__(self, **_kwargs: object) -> None:
            raise AssertionError("camera must not construct an IntercomDialer")

    class ExistingDialer:
        host = "192.0.2.20"

        def __init__(self) -> None:
            self.camera_count_callback = None

        def set_camera_count_callback(self, callback: object) -> None:
            self.camera_count_callback = callback

    existing_dialer = ExistingDialer()
    runtime = SimpleNamespace(
        intercom_dialer=existing_dialer,
        talkback_lease=object(),
    )

    class Profile:
        media_profile = object()

        @staticmethod
        def supports(capability: object) -> bool:
            return capability is camera.GatewayCapability.VIDEO_STREAM

    entry_data = {
        "gateway_profile": Profile(),
        "runtime": runtime,
        "intercom_dialer": existing_dialer,
    }
    hass = SimpleNamespace(
        data={"abb_welcome": {"entry-1": entry_data}},
    )
    unload_callbacks: list[Any] = []
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={
            "sip_username": "client",
            "sip_password": "secret",
            "sip_domain": "example.invalid",
            "gateway_ip": "192.0.2.20",
            "gateway_uuid": "gateway-1",
            "doors": [
                {
                    "name": "Front door",
                    "address": "sip:door@example.invalid",
                    "station_id": "door-1",
                }
            ],
        },
        options={},
        async_on_unload=unload_callbacks.append,
    )
    camera.IntercomDialer = ForbiddenDialer
    entities: list[object] = []

    asyncio.run(camera.async_setup_entry(hass, entry, entities.extend))

    assert len(entities) == 1
    assert entities[0]._coordinator.session.kwargs["dialer"] is existing_dialer
    assert entry_data["intercom_dialer"] is existing_dialer
    assert callable(existing_dialer.camera_count_callback)
    assert unload_callbacks == []


def _load_button_for_runtime_contract() -> types.ModuleType:
    install_stubs()
    core = sys.modules["homeassistant.core"]
    core.HomeAssistant = object
    package_name = "abb_welcome_pr4_button_contract"

    class GatewayCapability(str, Enum):
        UNLOCK = "unlock"

    class ButtonEntity:
        hass: object

    local_modules = {
        f"{package_name}.const": _module(
            f"{package_name}.const", DOMAIN="abb_welcome"
        ),
        f"{package_name}.coordinator": _module(
            f"{package_name}.coordinator", ABBWelcomeCoordinator=object
        ),
        f"{package_name}.device": _module(
            f"{package_name}.device",
            gateway_device_info=lambda *_args, **_kwargs: {},
        ),
        f"{package_name}.gateway_profile": _module(
            f"{package_name}.gateway_profile",
            GatewayCapability=GatewayCapability,
            GatewayProfile=object,
        ),
        f"{package_name}.gateway_runtime": _module(
            f"{package_name}.gateway_runtime", GatewayRuntime=object
        ),
    }
    dependencies = {
        "homeassistant.components": _module("homeassistant.components"),
        "homeassistant.components.button": _module(
            "homeassistant.components.button", ButtonEntity=ButtonEntity
        ),
        "homeassistant.const": _module(
            "homeassistant.const",
            EntityCategory=SimpleNamespace(DIAGNOSTIC="diagnostic"),
        ),
        "homeassistant.exceptions": _module(
            "homeassistant.exceptions", HomeAssistantError=RuntimeError
        ),
        "homeassistant.helpers.entity_platform": _module(
            "homeassistant.helpers.entity_platform", AddEntitiesCallback=object
        ),
    }
    return _load_isolated_module(
        package_name, "button", local_modules, dependencies
    )


def test_unlock_button_delegates_only_to_entry_runtime() -> None:
    button = _load_button_for_runtime_contract()
    calls: list[tuple[object, dict[str, object]]] = []

    class Runtime:
        async def async_unlock(
            self, hass: object, door: dict[str, object]
        ) -> bool:
            calls.append((hass, door))
            return True

    class Profile:
        @staticmethod
        def supports(capability: object) -> bool:
            return capability is button.GatewayCapability.UNLOCK

    class ForbiddenDialer:
        def __getattr__(self, name: str) -> object:
            raise AssertionError(f"button reached entry dialer attribute {name}")

    runtime = Runtime()
    door = {
        "name": "Front door",
        "address": "sip:door@example.invalid",
        "station_id": "door-1",
    }
    hass = SimpleNamespace(
        data={
            "abb_welcome": {
                "entry-1": {
                    "runtime": runtime,
                    "coordinator": SimpleNamespace(has_certs=False),
                    "gateway_profile": Profile(),
                    "intercom_dialer": ForbiddenDialer(),
                }
            }
        }
    )
    entry = SimpleNamespace(
        entry_id="entry-1",
        data={"gateway_uuid": "gateway-1", "doors": [door]},
    )
    entities: list[object] = []

    asyncio.run(button.async_setup_entry(hass, entry, entities.extend))
    assert len(entities) == 1
    assert entities[0]._attr_extra_state_attributes == {"station_id": "door-1"}
    entities[0].hass = hass
    asyncio.run(entities[0].async_press())

    assert calls == [(hass, door)]

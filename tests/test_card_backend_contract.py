"""Backend contracts consumed by the model-neutral ABB intercom card."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import types
from dataclasses import dataclass
from types import SimpleNamespace

import pytest
from conftest import PACKAGE_ROOT, install_stubs, load_modules

SHARED = load_modules(
    "const",
    "gateway_profile",
    "gateway_runtime",
    "media_pipeline",
)
CONST = SHARED["const"]
PROFILE = SHARED["gateway_profile"]
RUNTIME = SHARED["gateway_runtime"]
MEDIA = SHARED["media_pipeline"]

PROFILE_KINDS = (
    PROFILE.GATEWAY_KIND_MRANGE,
    PROFILE.GATEWAY_KIND_M22401,
)


def _module(name: str, **attrs: object) -> types.ModuleType:
    module = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    return module


class _HomeAssistantError(Exception):
    pass


class _Services:
    def __init__(self) -> None:
        self.handlers: dict[tuple[str, str], object] = {}
        self.schemas: dict[tuple[str, str], object] = {}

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
        self.schemas[(domain, service)] = _kwargs.get("schema")


def _load_integration_init(
    arm_calls: list[dict[str, object]],
    release_calls: list[dict[str, object]],
) -> types.ModuleType:
    """Import ``__init__.py`` with an observable, side-effect-free arm hook."""
    install_stubs()
    package_name = (
        "abb_welcome_card_service_contract_"
        f"{id(arm_calls)}_{id(release_calls)}"
    )
    path = PACKAGE_ROOT / "__init__.py"
    spec = importlib.util.spec_from_file_location(
        package_name,
        path,
        submodule_search_locations=[str(PACKAGE_ROOT)],
    )
    assert spec is not None and spec.loader is not None
    integration = importlib.util.module_from_spec(spec)

    def record_arm(
        hass: object,
        entry_id: str,
        *,
        reason: str,
        duration: float,
        station_id: str,
        owner_token: str | None = None,
    ) -> None:
        arm_calls.append(
            {
                "hass": hass,
                "entry_id": entry_id,
                "reason": reason,
                "duration": duration,
                "station_id": station_id,
                "owner_token": owner_token,
            }
        )

    def record_release(
        hass: object,
        entry_id: str,
        *,
        station_id: str,
        owner_token: str,
    ) -> bool:
        release_calls.append(
            {
                "hass": hass,
                "entry_id": entry_id,
                "station_id": station_id,
                "owner_token": owner_token,
            }
        )
        return True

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
            MANUAL_ARM_SECONDS=180,
            RING_ARM_SECONDS=120,
            arm=record_arm,
            disarm=lambda *_args, **_kwargs: None,
            is_pickup_allowed=lambda *_args, **_kwargs: False,
            release_manual_arm=record_release,
            set_pickup_allowed=lambda *_args, **_kwargs: None,
        ),
        f"{package_name}.text": _module(
            f"{package_name}.text",
            decode_gateway_text=lambda value: str(value),
            repair_utf8_mojibake=lambda value: value,
        ),
    }
    dependency_modules = {
        "voluptuous": _module(
            "voluptuous",
            Schema=lambda value: value,
            Optional=lambda key, **_kwargs: key,
            Required=lambda key, **_kwargs: key,
            Any=lambda *values: values[0],
            All=lambda *values: values[0],
            Coerce=lambda value: value,
            Range=lambda **_kwargs: object(),
        ),
        "homeassistant.config_entries": _module(
            "homeassistant.config_entries", ConfigEntry=object
        ),
        "homeassistant.const": _module("homeassistant.const", Platform=object),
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


@pytest.mark.parametrize("gateway_kind", PROFILE_KINDS)
def test_arm_streaming_is_entry_and_station_scoped_for_every_profile(
    gateway_kind: str,
) -> None:
    arm_calls: list[dict[str, object]] = []
    release_calls: list[dict[str, object]] = []
    integration = _load_integration_init(arm_calls, release_calls)
    target_entry = "entry-target"
    hass = SimpleNamespace(
        data={
            CONST.DOMAIN: {
                "entry-other": {
                    "gateway_profile": PROFILE.get_gateway_profile(
                        PROFILE_KINDS[0]
                    )
                },
                target_entry: {
                    "gateway_profile": PROFILE.get_gateway_profile(gateway_kind)
                },
            }
        },
        services=_Services(),
    )
    integration._async_register_services(hass)
    handler = hass.services.handlers[
        (CONST.DOMAIN, integration.SERVICE_ARM_STREAMING)
    ]

    asyncio.run(
        handler(
            SimpleNamespace(
                data={
                    "entry_id": target_entry,
                    "station_id": "station-7",
                    "duration": 45,
                }
            )
        )
    )

    assert arm_calls == [
        {
            "hass": hass,
            "entry_id": target_entry,
            "reason": "manual",
            "duration": 45.0,
            "station_id": "station-7",
            "owner_token": None,
        }
    ]
    assert release_calls == []


def test_owner_token_arm_and_release_round_trip_through_public_service() -> None:
    arm_calls: list[dict[str, object]] = []
    release_calls: list[dict[str, object]] = []
    integration = _load_integration_init(arm_calls, release_calls)
    entry_id = "entry-target"
    hass = SimpleNamespace(
        data={CONST.DOMAIN: {entry_id: {}}},
        services=_Services(),
    )
    integration._async_register_services(hass)
    service_key = (CONST.DOMAIN, integration.SERVICE_ARM_STREAMING)
    handler = hass.services.handlers[service_key]

    asyncio.run(
        handler(
            SimpleNamespace(
                data={
                    "entry_id": entry_id,
                    "station_id": "station-7",
                    "duration": 60,
                    "owner_token": "card-lease-7",
                }
            )
        )
    )
    asyncio.run(
        handler(
            SimpleNamespace(
                data={
                    "entry_id": entry_id,
                    "station_id": "station-7",
                    "owner_token": "card-lease-7",
                    "release": True,
                }
            )
        )
    )

    assert arm_calls == [
        {
            "hass": hass,
            "entry_id": entry_id,
            "reason": "manual",
            "duration": 60.0,
            "station_id": "station-7",
            "owner_token": "card-lease-7",
        }
    ]
    assert release_calls == [
        {
            "hass": hass,
            "entry_id": entry_id,
            "station_id": "station-7",
            "owner_token": "card-lease-7",
        }
    ]
    assert {
        "entry_id",
        "station_id",
        "duration",
        "owner_token",
        "release",
    }.issubset(hass.services.schemas[service_key])


def test_release_missing_scope_or_unknown_entry_is_noop_not_fanout() -> None:
    arm_calls: list[dict[str, object]] = []
    release_calls: list[dict[str, object]] = []
    integration = _load_integration_init(arm_calls, release_calls)
    hass = SimpleNamespace(
        data={
            CONST.DOMAIN: {
                "entry-a": {},
                "entry-b": {},
            }
        },
        services=_Services(),
    )
    integration._async_register_services(hass)
    handler = hass.services.handlers[
        (CONST.DOMAIN, integration.SERVICE_ARM_STREAMING)
    ]

    invalid_releases = (
        {
            "station_id": "station-7",
            "owner_token": "card-lease-7",
            "release": True,
        },
        {
            "entry_id": "entry-a",
            "owner_token": "card-lease-7",
            "release": True,
        },
        {
            "entry_id": "entry-a",
            "station_id": "station-7",
            "release": True,
        },
        {
            "entry_id": "entry-unknown",
            "station_id": "station-7",
            "owner_token": "card-lease-7",
            "release": True,
        },
    )
    for data in invalid_releases:
        asyncio.run(handler(SimpleNamespace(data=data)))

    assert arm_calls == []
    assert release_calls == []


class _FakeDatagramTransport:
    def __init__(self) -> None:
        self.sent: list[tuple[bytes, tuple[str, int]]] = []

    def sendto(self, data: bytes, dest: tuple[str, int]) -> None:
        self.sent.append((data, dest))


async def _wait_for_packet(
    transport: _FakeDatagramTransport,
    *,
    timeout: float = 1.0,
) -> None:
    async with asyncio.timeout(timeout):
        while not transport.sent:
            await asyncio.sleep(0)


@pytest.mark.parametrize("gateway_kind", PROFILE_KINDS)
def test_talk_start_is_silent_until_pcm_and_stop_is_immediately_silent(
    gateway_kind: str,
) -> None:
    async def _exercise() -> None:
        media_profile = PROFILE.get_gateway_profile(gateway_kind).media_profile
        assert media_profile is not None
        transport = _FakeDatagramTransport()
        sender = MEDIA._PCMATalkSender(
            transport,
            ("192.0.2.1", 4000),
            samples_per_packet=media_profile.samples_per_packet,
            packet_rate=media_profile.packets_per_second,
        )
        await sender.start()
        try:
            # A live media session and a card hold must both remain silent
            # until the browser delivers actual microphone PCM.
            await asyncio.sleep(sender.interval * 2.5)
            assert transport.sent == []
            sender.start_talk()
            await asyncio.sleep(sender.interval * 2.5)
            assert transport.sent == []
            assert sender.stats()["silence_packets"] == 0

            pcm = b"\x00\x00" * media_profile.samples_per_packet
            assert sender.feed_pcm16le(pcm) == 1
            await _wait_for_packet(transport)
            assert MEDIA._rtp_payload(transport.sent[0][0]) == (
                b"\xd5" * media_profile.samples_per_packet
            )

            sender.stop_talk()
            sent_after_stop = len(transport.sent)
            await asyncio.sleep(sender.interval * 2.5)
            assert len(transport.sent) == sent_after_stop
        finally:
            await sender.stop()

    asyncio.run(_exercise())


@dataclass
class _Door:
    name: str
    address: str
    station_id: str


class _RtspServer:
    port = 0
    session_count = 0
    url = ""

    def __init__(self, **_kwargs: object) -> None:
        pass


class _Coordinator:
    panel_audio = True
    talkback_ready = True
    talkback_owned = True
    client_count = 0
    active = False

    def talkback_stats(self) -> dict[str, object]:
        return {
            "talking": False,
            "packets": 0,
            "voice_packets": 0,
            "owner": "secret-card-capability-token",
        }


def _load_camera() -> types.ModuleType:
    """Load camera.py with only the dependencies needed by entity metadata."""
    install_stubs()
    core = sys.modules["homeassistant.core"]
    core.HomeAssistant = object

    class _ClientError(Exception):
        pass

    class _ClientTimeout:
        def __init__(self, **_kwargs: object) -> None:
            pass

    class _Camera:
        def async_write_ha_state(self) -> None:
            pass

    class _CameraCapabilities:
        def __init__(self, **kwargs: object) -> None:
            self.kwargs = kwargs

    class _Message:
        def __init__(self, *args: object, **kwargs: object) -> None:
            self.args = args
            self.kwargs = kwargs

    package_name = "abb_welcome_card_camera_contract"
    package = _module(package_name)
    package.__path__ = [str(PACKAGE_ROOT)]

    local_modules = {
        package_name: package,
        f"{package_name}.const": CONST,
        f"{package_name}.device": _module(
            f"{package_name}.device",
            gateway_device_info=lambda *_args, **_kwargs: {},
        ),
        f"{package_name}.gateway_profile": PROFILE,
        f"{package_name}.gateway_runtime": RUNTIME,
        f"{package_name}.intercom_dialer": _module(
            f"{package_name}.intercom_dialer",
            Door=_Door,
            IntercomDialer=object,
        ),
        f"{package_name}.media_pipeline": _module(
            f"{package_name}.media_pipeline", StreamSession=object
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
                target_station_id=""
            ),
            is_armed=lambda *_args, **_kwargs: True,
            is_pickup_allowed=lambda *_args, **_kwargs: False,
            is_stream_allowed=lambda *_args, **_kwargs: True,
            signal_armed_changed=lambda *_args, **_kwargs: "signal",
        ),
    }
    dependency_modules = {
        "aiohttp": _module(
            "aiohttp",
            ClientError=_ClientError,
            ClientSession=object,
            ClientTimeout=_ClientTimeout,
        ),
        "go2rtc_client": _module("go2rtc_client"),
        "go2rtc_client.ws": _module(
            "go2rtc_client.ws",
            Go2RtcWsClient=object,
            WebRTCAnswer=_Message,
            WebRTCCandidate=_Message,
            WebRTCOffer=_Message,
            WsError=_Message,
        ),
        "webrtc_models": _module(
            "webrtc_models", RTCIceCandidateInit=_Message
        ),
        "homeassistant.components": _module("homeassistant.components"),
        "homeassistant.components.camera": _module(
            "homeassistant.components.camera",
            Camera=_Camera,
            CameraCapabilities=_CameraCapabilities,
            CameraEntityFeature=SimpleNamespace(STREAM=1),
            StreamType=SimpleNamespace(WEB_RTC="web_rtc"),
            WebRTCAnswer=_Message,
            WebRTCCandidate=_Message,
            WebRTCError=_Message,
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

    replacements = {**local_modules, **dependency_modules}
    previous = {name: sys.modules.get(name) for name in replacements}
    sys.modules.update(replacements)
    try:
        full_name = f"{package_name}.camera"
        spec = importlib.util.spec_from_file_location(
            full_name,
            PACKAGE_ROOT / "camera.py",
        )
        assert spec is not None and spec.loader is not None
        camera = importlib.util.module_from_spec(spec)
        sys.modules[full_name] = camera
        spec.loader.exec_module(camera)
        return camera
    finally:
        for name, old_module in previous.items():
            if old_module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old_module


CAMERA = _load_camera()


def _card_attributes(gateway_kind: str) -> dict[str, object]:
    entry_id = "entry-7"
    hass = SimpleNamespace(
        data={CONST.DOMAIN: {entry_id: {}}},
        config=SimpleNamespace(internal_url=None, external_url=None, api=None),
    )
    entity = CAMERA.ABBWelcomeCamera(
        hass=hass,
        entry_id=entry_id,
        coordinator=_Coordinator(),
        door=_Door(
            "Front door",
            "sip:station-7@example.test",
            "station-7",
        ),
        gateway_uuid="gateway-7",
        profile=PROFILE.get_gateway_profile(gateway_kind),
        camera_index=None,
        camera_count=1,
        station_type="outdoor",
        can_unlock=True,
    )
    return entity.extra_state_attributes


def test_camera_exposes_same_model_neutral_card_identity_for_all_profiles() -> None:
    contracts = {
        kind: _card_attributes(kind)
        for kind in PROFILE_KINDS
    }
    expected = {
        "config_entry_id": "entry-7",
        "station_id": "station-7",
        "can_unlock": True,
        "camera_count": 1,
        "camera_interface": False,
    }

    for attributes in contracts.values():
        assert {key: attributes[key] for key in expected} == expected
        assert attributes["talkback_owned"] is True
        assert "talkback_owner" not in attributes
        assert "secret-card-capability-token" not in repr(attributes)

    assert set(contracts[PROFILE_KINDS[0]]) == set(contracts[PROFILE_KINDS[1]])


def test_talkback_diagnostics_remove_the_owner_capability_token() -> None:
    arm_calls: list[dict[str, object]] = []
    release_calls: list[dict[str, object]] = []
    integration = _load_integration_init(arm_calls, release_calls)

    assert integration._redacted_talkback_stats(
        {"owner": "secret-card-capability-token", "packets": 3}
    ) == {"packets": 3}

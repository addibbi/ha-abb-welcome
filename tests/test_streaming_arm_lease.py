"""Ownership contracts for conditionally releasing manual streaming arms."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import types

from conftest import PACKAGE_ROOT, install_stubs, load_modules

CONST = load_modules("const")["const"]


def _module(name: str, **attrs: object) -> types.ModuleType:
    module = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(module, key, value)
    return module


def _load_streaming_state() -> tuple[types.ModuleType, list[tuple[object, str]]]:
    install_stubs()
    sys.modules["homeassistant.core"].HomeAssistant = object
    dispatched: list[tuple[object, str]] = []
    package_name = "abb_welcome_streaming_arm_lease_contract"
    package = _module(package_name)
    package.__path__ = [str(PACKAGE_ROOT)]
    dispatcher = _module(
        "homeassistant.helpers.dispatcher",
        async_dispatcher_send=lambda hass, signal: dispatched.append(
            (hass, signal)
        ),
    )
    replacements = {
        package_name: package,
        f"{package_name}.const": CONST,
        "homeassistant.helpers.dispatcher": dispatcher,
    }
    previous = {name: sys.modules.get(name) for name in replacements}
    sys.modules.update(replacements)
    try:
        full_name = f"{package_name}.streaming_state"
        spec = importlib.util.spec_from_file_location(
            full_name,
            PACKAGE_ROOT / "streaming_state.py",
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[full_name] = module
        spec.loader.exec_module(module)
        return module, dispatched
    finally:
        for name, old_module in previous.items():
            if old_module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old_module


STREAMING, DISPATCHED = _load_streaming_state()


class _Hass:
    def __init__(self) -> None:
        self.data: dict[str, object] = {}

    def async_create_background_task(
        self,
        coro: object,
        *,
        name: str,
    ) -> asyncio.Task[None]:
        return asyncio.create_task(coro, name=name)


async def _finish_cancelled(*tasks: asyncio.Task[None] | None) -> None:
    await asyncio.gather(
        *(task for task in tasks if task is not None),
        return_exceptions=True,
    )


def test_exact_manual_lease_release_is_idempotent() -> None:
    async def _exercise() -> None:
        DISPATCHED.clear()
        hass = _Hass()
        STREAMING.arm(
            hass,
            "entry-7",
            reason=STREAMING.ARM_REASON_MANUAL,
            duration=3600,
            station_id="station-7",
            owner_token="card-lease-7",
        )
        state = STREAMING.get_state(hass, "entry-7")
        timer = state.auto_disarm_task

        assert state.owner_token == "card-lease-7"
        assert not STREAMING.release_manual_arm(
            hass,
            "entry-7",
            station_id="station-7",
            owner_token="stale-card",
        )
        assert state.armed
        assert STREAMING.release_manual_arm(
            hass,
            "entry-7",
            station_id="station-7",
            owner_token="card-lease-7",
        )
        assert not state.armed
        assert state.reason == ""
        assert state.target_station_id == ""
        assert state.owner_token == ""
        assert state.auto_disarm_task is None

        # A delayed duplicate release from the same frontend cleanup is safe.
        assert not STREAMING.release_manual_arm(
            hass,
            "entry-7",
            station_id="station-7",
            owner_token="card-lease-7",
        )
        await _finish_cancelled(timer)
        assert len(DISPATCHED) == 2

    asyncio.run(_exercise())


def test_ring_and_superseding_manual_owner_cannot_be_clobbered() -> None:
    async def _exercise() -> None:
        hass = _Hass()
        STREAMING.arm(
            hass,
            "entry-7",
            reason=STREAMING.ARM_REASON_MANUAL,
            duration=3600,
            station_id="station-7",
            owner_token="old-card",
        )
        old_timer = STREAMING.get_state(hass, "entry-7").auto_disarm_task

        STREAMING.arm(
            hass,
            "entry-7",
            reason=STREAMING.ARM_REASON_RING,
            duration=3600,
            station_id="station-7",
            owner_token="must-be-ignored",
        )
        state = STREAMING.get_state(hass, "entry-7")
        ring_timer = state.auto_disarm_task
        await _finish_cancelled(old_timer)
        assert state.reason == STREAMING.ARM_REASON_RING
        assert state.owner_token == ""
        assert not STREAMING.release_manual_arm(
            hass,
            "entry-7",
            station_id="station-7",
            owner_token="old-card",
        )
        assert state.armed
        assert state.reason == STREAMING.ARM_REASON_RING

        STREAMING.arm(
            hass,
            "entry-7",
            reason=STREAMING.ARM_REASON_MANUAL,
            duration=3600,
            station_id="station-7",
            owner_token="new-card",
        )
        new_timer = state.auto_disarm_task
        await _finish_cancelled(ring_timer)
        assert state.armed
        assert state.reason == STREAMING.ARM_REASON_MANUAL
        assert state.owner_token == "new-card"
        assert not STREAMING.release_manual_arm(
            hass,
            "entry-7",
            station_id="station-7",
            owner_token="old-card",
        )
        assert not STREAMING.release_manual_arm(
            hass,
            "entry-7",
            station_id="different-station",
            owner_token="new-card",
        )
        assert state.armed
        assert state.owner_token == "new-card"

        assert STREAMING.release_manual_arm(
            hass,
            "entry-7",
            station_id="station-7",
            owner_token="new-card",
        )
        await _finish_cancelled(new_timer)

    asyncio.run(_exercise())


def test_unknown_or_incomplete_release_does_not_create_state() -> None:
    hass = _Hass()

    assert not STREAMING.release_manual_arm(
        hass,
        "entry-unknown",
        station_id="station-7",
        owner_token="card-lease-7",
    )
    assert not STREAMING.release_manual_arm(
        hass,
        "",
        station_id="station-7",
        owner_token="card-lease-7",
    )
    assert not STREAMING.release_manual_arm(
        hass,
        "entry-unknown",
        station_id="",
        owner_token="card-lease-7",
    )
    assert not STREAMING.release_manual_arm(
        hass,
        "entry-unknown",
        station_id="station-7",
        owner_token="",
    )
    assert hass.data == {}


def test_auto_off_and_force_disarm_clear_owner_token() -> None:
    async def _exercise() -> None:
        hass = _Hass()
        STREAMING.arm(
            hass,
            "entry-auto",
            reason=STREAMING.ARM_REASON_MANUAL,
            duration=0,
            station_id="station-7",
            owner_token="auto-owner",
        )
        auto_state = STREAMING.get_state(hass, "entry-auto")
        auto_timer = auto_state.auto_disarm_task
        assert auto_timer is not None
        await auto_timer
        assert not auto_state.armed
        assert auto_state.owner_token == ""
        assert auto_state.target_station_id == ""
        assert auto_state.auto_disarm_task is None

        STREAMING.arm(
            hass,
            "entry-force",
            reason=STREAMING.ARM_REASON_MANUAL,
            duration=3600,
            station_id="station-7",
            owner_token="force-owner",
        )
        force_state = STREAMING.get_state(hass, "entry-force")
        force_timer = force_state.auto_disarm_task
        STREAMING.disarm(hass, "entry-force")
        await _finish_cancelled(force_timer)
        assert not force_state.armed
        assert force_state.owner_token == ""
        assert force_state.target_station_id == ""
        assert force_state.auto_disarm_task is None

    asyncio.run(_exercise())


def test_legacy_tokenless_manual_arm_remains_supported() -> None:
    async def _exercise() -> None:
        hass = _Hass()
        STREAMING.arm(
            hass,
            "entry-legacy",
            reason=STREAMING.ARM_REASON_MANUAL,
            duration=3600,
            station_id="station-legacy",
        )
        state = STREAMING.get_state(hass, "entry-legacy")
        timer = state.auto_disarm_task
        assert state.armed
        assert state.owner_token == ""
        assert STREAMING.is_stream_allowed(
            hass,
            "entry-legacy",
            "station-legacy",
        )
        assert not STREAMING.release_manual_arm(
            hass,
            "entry-legacy",
            station_id="station-legacy",
            owner_token="new-card",
        )

        STREAMING.disarm(hass, "entry-legacy")
        await _finish_cancelled(timer)
        assert not state.armed

    asyncio.run(_exercise())

"""Lifecycle contracts for the bundled Lovelace module registration."""

from __future__ import annotations

import asyncio
import json
import types
from unittest.mock import MagicMock, patch

from conftest import PACKAGE_ROOT, load_modules

frontend = load_modules("frontend")["frontend"]


class _RecordingHass:
    """Minimal Home Assistant surface used by frontend registration."""

    def __init__(self) -> None:
        self.data: dict = {}
        self.static_calls: list[list] = []
        self.http = types.SimpleNamespace(
            async_register_static_paths=self._register_static
        )

    async def _register_static(self, configs) -> None:
        self.static_calls.append(list(configs))

    async def async_add_executor_job(self, func, *args):
        return func(*args)


def _manifest_version() -> str:
    manifest = json.loads((PACKAGE_ROOT / "manifest.json").read_text())
    return str(manifest["version"])


def test_register_serves_content_versioned_card_url() -> None:
    hass = _RecordingHass()

    with patch.object(frontend.ha_frontend, "add_extra_js_url", MagicMock()) as add_url:
        result = asyncio.run(frontend.async_register_frontend(hass, "entry-a"))

    assert result is True
    assert len(hass.static_calls) == 1
    (config,) = hass.static_calls[0]
    assert config.url_path == "/abb_welcome/frontend"
    assert config.path.endswith("custom_components/abb_welcome/frontend")
    assert config.cache_headers is True
    add_url.assert_called_once_with(
        hass,
        f"/abb_welcome/frontend/abb-welcome-intercom-card.js?v={frontend._frontend_version()}",
    )
    assert frontend.DATA_FRONTEND not in hass.data.setdefault("abb_welcome", {})


def test_frontend_version_fingerprints_card_and_worklet(tmp_path) -> None:
    (tmp_path / frontend.CARD_FILENAME).write_text("card-a")
    (tmp_path / frontend.WORKLET_FILENAME).write_text("worklet-a")

    with (
        patch.object(frontend, "_FRONTEND_DIR", tmp_path),
        patch.object(frontend, "_manifest_version", return_value="1.6.0"),
    ):
        first = frontend._frontend_version()
        (tmp_path / frontend.CARD_FILENAME).write_text("card-b")
        card_changed = frontend._frontend_version()
        (tmp_path / frontend.WORKLET_FILENAME).write_text("worklet-b")
        worklet_changed = frontend._frontend_version()

    assert first.startswith("1.6.0-")
    assert len(first.rsplit("-", 1)[1]) == 8
    assert len({first, card_changed, worklet_changed}) == 3


def test_register_is_idempotent_per_entry_and_across_entries() -> None:
    hass = _RecordingHass()

    with patch.object(frontend.ha_frontend, "add_extra_js_url", MagicMock()) as add_url:
        assert asyncio.run(frontend.async_register_frontend(hass, "entry-a")) is True
        assert asyncio.run(frontend.async_register_frontend(hass, "entry-a")) is True
        assert asyncio.run(frontend.async_register_frontend(hass, "entry-b")) is True

    assert len(hass.static_calls) == 1
    add_url.assert_called_once()


def test_concurrent_entry_setup_registers_once() -> None:
    hass = _RecordingHass()
    route_entered = asyncio.Event()
    release_route = asyncio.Event()

    async def delayed_register(configs) -> None:
        hass.static_calls.append(list(configs))
        route_entered.set()
        await release_route.wait()

    hass.http.async_register_static_paths = delayed_register

    async def register_both() -> tuple[bool, bool]:
        first = asyncio.create_task(frontend.async_register_frontend(hass, "entry-a"))
        await route_entered.wait()
        second = asyncio.create_task(frontend.async_register_frontend(hass, "entry-b"))
        release_route.set()
        return tuple(await asyncio.gather(first, second))

    with patch.object(frontend.ha_frontend, "add_extra_js_url", MagicMock()) as add_url:
        assert asyncio.run(register_both()) == (True, True)

    assert len(hass.static_calls) == 1
    add_url.assert_called_once()


def test_unload_removes_module_only_after_last_entry() -> None:
    hass = _RecordingHass()

    with (
        patch.object(frontend.ha_frontend, "add_extra_js_url", MagicMock()) as add_url,
        patch.object(
            frontend.ha_frontend, "remove_extra_js_url", MagicMock(), create=True
        ) as remove_url,
    ):
        asyncio.run(frontend.async_register_frontend(hass, "entry-a"))
        asyncio.run(frontend.async_register_frontend(hass, "entry-b"))
        registered_url = add_url.call_args.args[1]

        assert asyncio.run(frontend.async_unregister_frontend(hass, "entry-a")) is True
        remove_url.assert_not_called()

        assert asyncio.run(frontend.async_unregister_frontend(hass, "entry-b")) is True
        remove_url.assert_called_once_with(hass, registered_url)

        assert asyncio.run(frontend.async_unregister_frontend(hass, "entry-b")) is True
        remove_url.assert_called_once()

        assert asyncio.run(frontend.async_register_frontend(hass, "entry-a")) is True

    assert len(hass.static_calls) == 1
    assert add_url.call_count == 2


def test_registration_failures_are_contained_and_retryable() -> None:
    hass = _RecordingHass()
    add_url = MagicMock(side_effect=[RuntimeError("frontend unavailable"), None])

    with patch.object(frontend.ha_frontend, "add_extra_js_url", add_url):
        assert asyncio.run(frontend.async_register_frontend(hass, "entry-a")) is False
        assert asyncio.run(frontend.async_register_frontend(hass, "entry-a")) is True

    assert len(hass.static_calls) == 1
    assert add_url.call_count == 2


def test_manifest_failure_is_contained_and_retryable() -> None:
    hass = _RecordingHass()

    with (
        patch.object(
            frontend,
            "_manifest_version",
            side_effect=[OSError("manifest unavailable"), _manifest_version()],
        ) as manifest_version,
        patch.object(frontend.ha_frontend, "add_extra_js_url", MagicMock()) as add_url,
    ):
        assert asyncio.run(frontend.async_register_frontend(hass, "entry-a")) is False
        assert asyncio.run(frontend.async_register_frontend(hass, "entry-a")) is True

    assert manifest_version.call_count == 2
    assert len(hass.static_calls) == 1
    add_url.assert_called_once()


def test_static_route_failure_is_contained_and_retryable() -> None:
    hass = _RecordingHass()
    attempts = 0

    async def register_with_one_failure(configs) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("HTTP frontend unavailable")
        hass.static_calls.append(list(configs))

    hass.http.async_register_static_paths = register_with_one_failure

    with patch.object(frontend.ha_frontend, "add_extra_js_url", MagicMock()) as add_url:
        assert asyncio.run(frontend.async_register_frontend(hass, "entry-a")) is False
        assert asyncio.run(frontend.async_register_frontend(hass, "entry-a")) is True

    assert attempts == 2
    assert len(hass.static_calls) == 1
    add_url.assert_called_once()


def test_unregister_failure_is_contained_and_retryable() -> None:
    hass = _RecordingHass()
    remove_url = MagicMock(side_effect=[RuntimeError("frontend busy"), None])

    with (
        patch.object(frontend.ha_frontend, "add_extra_js_url", MagicMock()),
        patch.object(
            frontend.ha_frontend,
            "remove_extra_js_url",
            remove_url,
            create=True,
        ),
    ):
        asyncio.run(frontend.async_register_frontend(hass, "entry-a"))
        assert asyncio.run(frontend.async_unregister_frontend(hass, "entry-a")) is False
        assert asyncio.run(frontend.async_unregister_frontend(hass, "entry-a")) is True

    assert remove_url.call_count == 2


def test_unregister_before_register_is_a_noop() -> None:
    hass = _RecordingHass()

    with patch.object(
        frontend.ha_frontend, "remove_extra_js_url", MagicMock(), create=True
    ) as remove_url:
        assert (
            asyncio.run(frontend.async_unregister_frontend(hass, "missing-entry"))
            is True
        )

    remove_url.assert_not_called()
    assert frontend.DATA_FRONTEND not in hass.data


def test_legacy_2024_1_static_registration_and_inert_unload() -> None:
    class _LegacyHass(_RecordingHass):
        def __init__(self) -> None:
            super().__init__()
            self.legacy_static_calls: list[tuple[str, str, bool]] = []
            self.http = types.SimpleNamespace(
                register_static_path=lambda url, path, cache: (
                    self.legacy_static_calls.append((url, path, cache))
                )
            )

    hass = _LegacyHass()
    with (
        patch.object(frontend, "StaticPathConfig", None),
        patch.object(frontend.ha_frontend, "add_extra_js_url", MagicMock()),
        patch.object(
            frontend.ha_frontend,
            "remove_extra_js_url",
            None,
            create=True,
        ),
    ):
        assert asyncio.run(frontend.async_register_frontend(hass, "entry-a")) is True
        assert asyncio.run(frontend.async_unregister_frontend(hass, "entry-a")) is True
        # A later reload reuses the still-registered legacy module URL and
        # static route rather than trying to mutate an API the core lacks.
        assert asyncio.run(frontend.async_register_frontend(hass, "entry-a")) is True

    assert len(hass.legacy_static_calls) == 1
    url_path, path, cache = hass.legacy_static_calls[0]
    assert url_path == frontend.FRONTEND_URL_BASE
    assert path.endswith("custom_components/abb_welcome/frontend")
    assert cache is True

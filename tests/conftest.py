"""Shared test scaffolding: run component modules without Home Assistant.

The suite deliberately runs without a Home Assistant install.  The helpers
here stub out the handful of ``homeassistant.*`` (and ``voluptuous``) symbols
that the pure-logic modules import, then load those modules under a synthetic
package so their relative imports resolve.
"""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

PACKAGE_ROOT = (
    Path(__file__).resolve().parents[1] / "custom_components" / "abb_welcome"
)

_STUB_PACKAGE = "abb_welcome_offline_tests"
_LOADED_MODULES: dict[str, types.ModuleType] = {}


def install_stubs() -> None:
    """Install import stubs for voluptuous and the homeassistant surface."""
    vol = types.ModuleType("voluptuous")
    vol.Schema = lambda value: value
    vol.Required = lambda key, **_kwargs: key
    vol.Optional = lambda key, **_kwargs: key
    vol.All = lambda *values: values[0]
    vol.Coerce = lambda value: value
    vol.Range = lambda **_kwargs: lambda value: value
    sys.modules["voluptuous"] = vol

    homeassistant = types.ModuleType("homeassistant")
    components = types.ModuleType("homeassistant.components")
    frontend = types.ModuleType("homeassistant.components.frontend")
    http = types.ModuleType("homeassistant.components.http")
    config_entries = types.ModuleType("homeassistant.config_entries")
    core = types.ModuleType("homeassistant.core")
    helpers = types.ModuleType("homeassistant.helpers")
    selector = types.ModuleType("homeassistant.helpers.selector")
    device_registry = types.ModuleType("homeassistant.helpers.device_registry")

    class ConfigEntry:
        pass

    class ConfigFlow:
        """Minimal flow base: results are plain dicts for easy assertions."""

        def __init_subclass__(cls, **_kwargs):
            return super().__init_subclass__()

        def async_create_entry(self, *, title, data):
            return {"type": "create_entry", "title": title, "data": data}

        def async_show_form(
            self,
            *,
            step_id,
            data_schema=None,
            errors=None,
            description_placeholders=None,
        ):
            return {
                "type": "form",
                "step_id": step_id,
                "data_schema": data_schema,
                "errors": errors or {},
                "description_placeholders": description_placeholders or {},
            }

        def async_show_menu(self, *, step_id, menu_options):
            return {
                "type": "menu",
                "step_id": step_id,
                "menu_options": menu_options,
            }

        def async_abort(self, *, reason):
            return {"type": "abort", "reason": reason}

        async def async_set_unique_id(self, unique_id):
            self._unique_id = unique_id

        def _abort_if_unique_id_configured(self):
            return None

        def _async_current_entries(self):
            return []

    class OptionsFlow:
        pass

    class StaticPathConfig:
        def __init__(self, url_path, path, cache_headers):
            self.url_path = url_path
            self.path = path
            self.cache_headers = cache_headers

    class TextSelectorType:
        PASSWORD = "password"

    class SelectSelectorMode:
        DROPDOWN = "dropdown"

    selector.TextSelectorType = TextSelectorType
    selector.SelectSelectorMode = SelectSelectorMode
    selector.TextSelectorConfig = lambda **kwargs: kwargs
    selector.SelectSelectorConfig = lambda **kwargs: kwargs
    selector.SelectOptionDict = lambda **kwargs: kwargs
    selector.TextSelector = lambda *_args, **_kwargs: str
    selector.SelectSelector = lambda *_args, **_kwargs: str
    selector.BooleanSelector = lambda *_args, **_kwargs: bool

    device_registry.DeviceInfo = dict

    config_entries.ConfigEntry = ConfigEntry
    config_entries.ConfigFlow = ConfigFlow
    config_entries.ConfigFlowResult = dict
    config_entries.OptionsFlow = OptionsFlow
    core.callback = lambda func: func
    frontend.add_extra_js_url = lambda *_args, **_kwargs: None
    frontend.remove_extra_js_url = lambda *_args, **_kwargs: None
    http.StaticPathConfig = StaticPathConfig
    components.frontend = frontend
    components.http = http
    helpers.selector = selector
    helpers.device_registry = device_registry

    sys.modules["homeassistant"] = homeassistant
    sys.modules["homeassistant.components"] = components
    sys.modules["homeassistant.components.frontend"] = frontend
    sys.modules["homeassistant.components.http"] = http
    sys.modules["homeassistant.config_entries"] = config_entries
    sys.modules["homeassistant.core"] = core
    sys.modules["homeassistant.helpers"] = helpers
    sys.modules["homeassistant.helpers.selector"] = selector
    sys.modules["homeassistant.helpers.device_registry"] = device_registry


def load_modules(*names: str) -> dict[str, types.ModuleType]:
    """Load component modules (plus stubs) under a synthetic package.

    Modules are cached for the whole test session, so every test file sees
    the same module objects — ``unittest.mock.patch.object`` on them works
    across files without re-executing the module code.
    """
    install_stubs()
    if _STUB_PACKAGE not in sys.modules:
        package = types.ModuleType(_STUB_PACKAGE)
        package.__path__ = [str(PACKAGE_ROOT)]
        sys.modules[_STUB_PACKAGE] = package

    result: dict[str, types.ModuleType] = {}
    for name in names:
        if name not in _LOADED_MODULES:
            full_name = f"{_STUB_PACKAGE}.{name}"
            if full_name in sys.modules:
                # Already pulled in as a dependency via a relative import —
                # reuse it so patch targets stay unique.
                _LOADED_MODULES[name] = sys.modules[full_name]
            else:
                spec = importlib.util.spec_from_file_location(
                    full_name, PACKAGE_ROOT / f"{name}.py"
                )
                module = importlib.util.module_from_spec(spec)
                sys.modules[full_name] = module
                spec.loader.exec_module(module)
                _LOADED_MODULES[name] = module
        result[name] = _LOADED_MODULES[name]
    return result


class FakeHass:
    """Just enough ``hass`` for config-flow steps driven from tests."""

    def __init__(self) -> None:
        self.config = types.SimpleNamespace(config_dir="/tmp")

    async def async_add_executor_job(self, func, *args):
        return func(*args)

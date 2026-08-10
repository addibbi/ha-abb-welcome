"""DeviceInfo unification tests."""

from __future__ import annotations

from pathlib import Path

import pytest
from conftest import load_modules

PACKAGE_ROOT = Path(__file__).resolve().parents[1] / "custom_components" / "abb_welcome"

PLATFORM_FILES = (
    "button.py", "event.py", "sensor.py", "binary_sensor.py",
    "switch.py", "camera.py", "image.py",
)


def test_no_platform_hardcodes_mrange_identity() -> None:
    for name in PLATFORM_FILES:
        source = (PACKAGE_ROOT / name).read_text()
        assert "IP Gateway (MRANGE)" not in source, name
        assert "ABB Welcome M22401-W" not in source, name


def test_helper_labels_follow_gateway_kind() -> None:
    modules = load_modules("device", "const", "gateway_profile")
    device = modules["device"]
    const = modules["const"]
    profiles = modules["gateway_profile"]
    mrange = device.gateway_device_info(
        "uuid-1", profiles.get_gateway_profile(const.GATEWAY_KIND_MRANGE)
    )
    assert mrange["name"] == "ABB Welcome Gateway"
    assert mrange["model"] == "IP Gateway (MRANGE)"
    assert mrange["identifiers"] == {(const.DOMAIN, "uuid-1")}
    m224 = device.gateway_device_info(
        "uuid-2", profiles.get_gateway_profile(const.GATEWAY_KIND_M22401)
    )
    assert m224["name"] == "ABB Welcome M22401-W"
    assert m224["model"] == "M22401-W Wi-Fi Indoor Station"
    with pytest.raises(ValueError):
        profiles.get_gateway_profile("some_future_kind")

"""Structural contract between the M22401 config flow and its consumers.

Replaces the old read-only guard tests, stated in the positive: every
``entry.data["<literal>"]`` bracket read (the KeyError-prone kind) must be a
key the M22401 flow actually writes, and ``async_setup_entry`` must no longer
special-case GATEWAY_KIND_M22401.
"""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path

from conftest import FakeHass, load_modules

PACKAGE_ROOT = (
    Path(__file__).resolve().parents[1] / "custom_components" / "abb_welcome"
)

# Files whose module code performs direct entry.data reads on the hot path.
BRACKET_READ_FILES = ("__init__.py", "camera.py")


def _bracket_literal_entry_data_keys(path: Path) -> set[str]:
    """Collect every ``entry.data["literal"]`` subscript in a source file."""
    tree = ast.parse(path.read_text())
    keys: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Subscript):
            continue
        value = node.value
        if not (isinstance(value, ast.Attribute) and value.attr == "data"):
            continue
        base = value.value
        if not (isinstance(base, ast.Name) and base.id == "entry"):
            continue
        literal = node.slice
        if isinstance(literal, ast.Constant) and isinstance(literal.value, str):
            keys.add(literal.value)
    return keys


def _m22401_flow_written_keys() -> set[str]:
    """Drive the confirm step for an M22401 flow and read what it writes."""
    modules = load_modules("config_flow", "const", "gateway_profile")
    flow_module = modules["config_flow"]
    const = modules["const"]
    flow = flow_module.ABBWelcomeConfigFlow()
    flow.hass = FakeHass()
    flow._profile = modules["gateway_profile"].get_gateway_profile(
        const.GATEWAY_KIND_M22401
    )
    flow._private_key_pem = b"key"
    flow._cert_pem = b"cert"
    result = asyncio.run(flow.async_step_confirm({"confirm": True}))
    assert result["type"] == "create_entry"
    return set(result["data"])


def test_every_bracket_read_is_a_key_the_m22401_flow_writes() -> None:
    written = _m22401_flow_written_keys()
    assert "gateway_admin_password" not in written
    for filename in BRACKET_READ_FILES:
        read = _bracket_literal_entry_data_keys(PACKAGE_ROOT / filename)
        missing = read - written
        assert not missing, (
            f"{filename} bracket-reads entry.data keys the M22401 flow never "
            f"writes (KeyError on setup): {sorted(missing)}"
        )


def test_setup_entry_no_longer_branches_on_m22401_kind() -> None:
    tree = ast.parse((PACKAGE_ROOT / "__init__.py").read_text())
    setup = next(
        node
        for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "async_setup_entry"
    )
    for node in ast.walk(setup):
        if not isinstance(node, ast.If):
            continue
        referenced = {
            sub.id for sub in ast.walk(node.test) if isinstance(sub, ast.Name)
        } | {
            sub.attr
            for sub in ast.walk(node.test)
            if isinstance(sub, ast.Attribute)
        }
        assert "GATEWAY_KIND_M22401" not in referenced, ast.dump(node.test)

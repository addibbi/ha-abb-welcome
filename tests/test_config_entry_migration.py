"""Config-entry migration contract across the known ABB Welcome forks."""

from __future__ import annotations

import ast
import asyncio
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import load_modules

MODULES = load_modules("migration", "const", "config_flow")
MIGRATION = MODULES["migration"]
CONST = MODULES["const"]
CONFIG_FLOW = MODULES["config_flow"]

MRANGE = "mrange_ip_gateway"
M22401 = "m22401_wifi_station"

PACKAGE_ROOT = (
    Path(__file__).resolve().parents[1] / "custom_components" / "abb_welcome"
)

COMMON_DATA = {
    "gateway_ip": "192.0.2.10",
    "sip_username": "sip-user",
    "sip_password": "sip-secret",
    "sip_domain": "sip.example.invalid",
    "doors": [
        {
            "name": "Front door",
            "address": "sip:100@sip.example.invalid",
            "station_id": "100",
            "body": "1",
            "index": 0,
        }
    ],
    "gateway_uuid": "gateway-uuid",
    "own_portal_uuid": "client-uuid",
    "client_name": "Home Assistant",
    "private_key_pem": "PRIVATE KEY SECRET",
    "certificate_pem": "CERTIFICATE DATA",
}


@pytest.mark.parametrize(
    ("version", "minor_version", "discriminators", "expected_kind"),
    [
        pytest.param(1, 1, {}, MRANGE, id="rankjie-v1"),
        pytest.param(
            1,
            1,
            {"device_type": "ip_gateway"},
            MRANGE,
            id="asiersan-ip-gateway-v1",
        ),
        pytest.param(
            1,
            1,
            {"device_type": "wifi_panel"},
            M22401,
            id="asiersan-wifi-panel-v1",
        ),
        pytest.param(
            1,
            1,
            {"gateway_kind": MRANGE, "device_type": "ip_gateway"},
            MRANGE,
            id="v1-coherent-mrange-discriminators",
        ),
        pytest.param(
            1,
            1,
            {"gateway_kind": M22401, "device_type": "wifi_panel"},
            M22401,
            id="v1-coherent-m22401-discriminators",
        ),
        pytest.param(
            2,
            1,
            {"gateway_kind": MRANGE},
            MRANGE,
            id="local-mrange-v2-1",
        ),
        pytest.param(
            2,
            1,
            {"gateway_kind": M22401},
            M22401,
            id="local-m22401-v2-1",
        ),
        pytest.param(
            2,
            1,
            {"gateway_kind": MRANGE, "device_type": "wifi_panel"},
            M22401,
            id="repair-old-migration-wifi-misclassified-as-mrange",
        ),
        pytest.param(
            2,
            1,
            {"device_type": "wifi_panel"},
            M22401,
            id="repair-v2-1-missing-kind-with-known-device",
        ),
    ],
)
def test_known_entry_shapes_map_to_a_canonical_gateway_kind(
    version: int,
    minor_version: int,
    discriminators: dict[str, object],
    expected_kind: str,
) -> None:
    source = {**COMMON_DATA, **discriminators}

    migrated = MIGRATION.migrate_entry_data(
        source, version=version, minor_version=minor_version
    )

    assert migrated[CONST.CONF_GATEWAY_KIND] == expected_kind
    assert "device_type" not in migrated
    assert source == {**COMMON_DATA, **discriminators}


@pytest.mark.parametrize(
    ("portal_url", "expected"),
    [
        pytest.param(None, CONST.DEFAULT_PORTAL_URL, id="missing"),
        pytest.param("", CONST.DEFAULT_PORTAL_URL, id="empty"),
        pytest.param(
            "https://portal.example.invalid",
            "https://portal.example.invalid",
            id="custom",
        ),
    ],
)
def test_portal_url_is_defaulted_only_when_not_configured(
    portal_url: str | None, expected: str
) -> None:
    data: dict[str, object] = {"gateway_kind": MRANGE}
    if portal_url is not None:
        data["portal_url"] = portal_url

    migrated = MIGRATION.migrate_entry_data(data, version=2, minor_version=1)

    assert migrated["portal_url"] == expected


def test_migration_preserves_credentials_options_and_unknown_extra_data() -> None:
    extra_value = {"nested": [b"opaque", {"enabled": False}]}
    source = {
        **COMMON_DATA,
        "gateway_kind": M22401,
        "gateway_client_type": "welcome-panel",
        "panel_audio": False,
        "future_extra": extra_value,
        "portal_url": "https://portal.example.invalid",
    }
    before = deepcopy(source)

    migrated = MIGRATION.migrate_entry_data(source, version=2, minor_version=1)

    for key in COMMON_DATA:
        assert migrated[key] == before[key]
    assert migrated["gateway_client_type"] == "welcome-panel"
    assert migrated["panel_audio"] is False
    assert migrated["future_extra"] == extra_value
    assert migrated["portal_url"] == "https://portal.example.invalid"
    assert source == before


@pytest.mark.parametrize(
    ("kind", "present_key", "removed_keys"),
    [
        pytest.param(
            MRANGE,
            "gateway_admin_password",
            {"gateway_client_type", "discovered_outdoor_station"},
            id="mrange",
        ),
        pytest.param(
            M22401,
            "gateway_client_type",
            {"gateway_admin_password", "discovered_outdoor_station"},
            id="m22401",
        ),
    ],
)
def test_model_specific_fields_are_cleaned_without_losing_valid_fields(
    kind: str, present_key: str, removed_keys: set[str]
) -> None:
    source = {
        **COMMON_DATA,
        "gateway_kind": kind,
        "gateway_admin_password": "admin-secret",
        "gateway_client_type": "welcome-panel",
        "discovered_outdoor_station": "malformed legacy value",
        "panel_audio": False,
    }

    migrated = MIGRATION.migrate_entry_data(source, version=2, minor_version=1)

    assert migrated[present_key] == source[present_key]
    assert removed_keys.isdisjoint(migrated)
    assert migrated["panel_audio"] is False


def test_discovered_station_is_normalized_and_merged_for_m22401() -> None:
    source = {
        "gateway_kind": M22401,
        "sip_domain": "sip.example.invalid",
        "doors": [],
        "discovered_outdoor_station": {
            "address": "sip:200@wrong.invalid;transport=tls;user=phone",
            "station_id": "200",
            "name": "  Courtyard  ",
        },
    }

    migrated = MIGRATION.migrate_entry_data(source, version=2, minor_version=1)

    assert "discovered_outdoor_station" not in migrated
    assert migrated["doors"] == [
        {
            "name": "Courtyard",
            "address": "sip:200@sip.example.invalid",
            "station_id": "200",
            "body": "1",
        }
    ]
    assert "index" not in migrated["doors"][0]


def test_discovered_station_uses_a_clean_sip_address_without_domain_metadata() -> None:
    source = {
        "gateway_kind": M22401,
        "doors": [],
        "discovered_outdoor_station": {
            "address": "sip:201@legacy.example.invalid;transport=tls;user=phone",
            "station_id": "201",
            "name": "Side gate",
        },
    }

    migrated = MIGRATION.migrate_entry_data(source, version=2, minor_version=1)

    assert migrated["doors"] == [
        {
            "name": "Side gate",
            "address": "sip:201@legacy.example.invalid",
            "station_id": "201",
            "body": "1",
        }
    ]


@pytest.mark.parametrize("dedupe_field", ["station_id", "address"])
def test_discovered_station_does_not_duplicate_an_acl_door(
    dedupe_field: str,
) -> None:
    existing = {
        "name": "Authoritative ACL name",
        "address": "sip:202@sip.example.invalid",
        "station_id": "202",
        "body": "9",
        "index": 3,
    }
    discovered = {
        "name": "Learned name",
        "address": "sip:202@sip.example.invalid;transport=tls",
        "station_id": "202",
    }
    if dedupe_field == "station_id":
        discovered["address"] = "sip:202@other.example.invalid"
    else:
        # The ACL may carry an alias as station_id while its canonical SIP
        # address is the same one learned from INVITE.
        existing["station_id"] = "acl-alias"
    source = {
        "gateway_kind": M22401,
        "sip_domain": "sip.example.invalid",
        "doors": [existing],
        "discovered_outdoor_station": discovered,
    }

    migrated = MIGRATION.migrate_entry_data(source, version=2, minor_version=1)

    assert migrated["doors"] == [existing]
    assert "discovered_outdoor_station" not in migrated


@pytest.mark.parametrize(
    "malformed",
    [
        pytest.param(None, id="null"),
        pytest.param("sip:203@sip.example.invalid", id="not-a-mapping"),
        pytest.param({}, id="empty-mapping"),
        pytest.param(
            {"station_id": "bad station id", "address": "not-a-sip-uri"},
            id="invalid-station-and-uri",
        ),
    ],
)
def test_malformed_discovered_station_is_dropped_fail_closed(
    malformed: object,
) -> None:
    existing = dict(COMMON_DATA["doors"][0])
    source = {
        "gateway_kind": M22401,
        "sip_domain": "sip.example.invalid",
        "doors": [existing],
        "discovered_outdoor_station": malformed,
    }

    migrated = MIGRATION.migrate_entry_data(source, version=2, minor_version=1)

    assert migrated["doors"] == [existing]
    assert "discovered_outdoor_station" not in migrated


@pytest.mark.parametrize(
    "unexpected_doors",
    [
        pytest.param(({"station_id": "legacy"},), id="tuple"),
        pytest.param(["opaque-legacy-value"], id="non-mapping-item"),
        pytest.param("opaque-legacy-value", id="string"),
    ],
)
def test_discovery_merge_never_destroys_an_unknown_door_shape(
    unexpected_doors: object,
) -> None:
    source = {
        "gateway_kind": M22401,
        "sip_domain": "sip.example.invalid",
        "doors": unexpected_doors,
        "discovered_outdoor_station": {
            "station_id": "204",
            "address": "sip:204@sip.example.invalid",
        },
    }

    migrated = MIGRATION.migrate_entry_data(source, version=2, minor_version=1)

    assert migrated["doors"] == unexpected_doors
    assert "discovered_outdoor_station" not in migrated


@pytest.mark.parametrize(
    ("version", "minor_version", "data"),
    [
        pytest.param(
            2, 1, {}, id="v2-discriminator-missing"
        ),
        pytest.param(
            2,
            1,
            {"gateway_kind": "future_gateway"},
            id="unknown-kind",
        ),
        pytest.param(
            1,
            1,
            {"device_type": "future_device"},
            id="unknown-device-type",
        ),
        pytest.param(
            1,
            1,
            {"device_type": None},
            id="explicit-null-device-type",
        ),
        pytest.param(
            2,
            1,
            {"gateway_kind": M22401, "device_type": "ip_gateway"},
            id="conflicting-m22401-and-ip",
        ),
        pytest.param(
            1,
            1,
            {"gateway_kind": MRANGE, "device_type": "wifi_panel"},
            id="conflict-not-covered-by-v2-1-repair-signature",
        ),
        pytest.param(
            2,
            3,
            {"gateway_kind": MRANGE},
            id="future-minor",
        ),
        pytest.param(
            3,
            0,
            {"gateway_kind": MRANGE},
            id="future-major",
        ),
        pytest.param(
            0,
            1,
            {"gateway_kind": MRANGE},
            id="unsupported-old-major",
        ),
    ],
)
def test_ambiguous_unknown_and_future_entries_fail_closed(
    version: int, minor_version: int, data: dict[str, object]
) -> None:
    before = deepcopy(data)

    with pytest.raises(MIGRATION.MigrationError):
        MIGRATION.migrate_entry_data(
            data, version=version, minor_version=minor_version
        )

    assert data == before


def test_migration_is_idempotent_at_target_version() -> None:
    source = {
        **COMMON_DATA,
        "gateway_kind": M22401,
        "gateway_admin_password": "stale-secret",
        "discovered_outdoor_station": {
            "station_id": "204",
            "address": "sip:204@sip.example.invalid;transport=tls",
        },
    }

    first = MIGRATION.migrate_entry_data(source, version=2, minor_version=1)
    second = MIGRATION.migrate_entry_data(first, version=2, minor_version=2)

    assert second == first
    assert second is not first


def _load_async_migrate_entry():
    """Compile the real hook in isolation from Home Assistant imports."""
    path = PACKAGE_ROOT / "__init__.py"
    tree = ast.parse(path.read_text())
    function = next(
        node
        for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name == "async_migrate_entry"
    )
    isolated = ast.Module(
        body=[
            ast.ImportFrom(
                module="__future__",
                names=[ast.alias(name="annotations")],
                level=0,
            ),
            function,
        ],
        type_ignores=[],
    )
    ast.fix_missing_locations(isolated)
    namespace = {
        "TARGET_VERSION": MIGRATION.TARGET_VERSION,
        "TARGET_MINOR_VERSION": MIGRATION.TARGET_MINOR_VERSION,
        "MigrationError": MIGRATION.MigrationError,
        "migrate_entry_data": MIGRATION.migrate_entry_data,
        "_LOGGER": SimpleNamespace(error=lambda *_args, **_kwargs: None),
    }
    exec(compile(isolated, path, "exec"), namespace)  # noqa: S102
    return namespace["async_migrate_entry"]


class _ConfigEntriesRecorder:
    def __init__(self) -> None:
        self.calls: list[tuple[object, dict[str, object]]] = []

    def async_update_entry(self, entry: object, **kwargs: object) -> None:
        self.calls.append((entry, kwargs))


def _run_migration_hook(entry: SimpleNamespace):
    recorder = _ConfigEntriesRecorder()
    hass = SimpleNamespace(config_entries=recorder)
    result = asyncio.run(_load_async_migrate_entry()(hass, entry))
    return result, recorder


def test_async_hook_updates_data_and_versions_without_touching_options() -> None:
    options = {
        "panel_audio": False,
        "future_hidden_option": {"enabled": False},
    }
    entry = SimpleNamespace(
        version=2,
        minor_version=1,
        data={
            "gateway_kind": MRANGE,
            "device_type": "wifi_panel",
            "gateway_admin_password": "stale-secret",
        },
        options=options,
    )

    result, recorder = _run_migration_hook(entry)

    assert result is True
    assert len(recorder.calls) == 1
    updated_entry, kwargs = recorder.calls[0]
    assert updated_entry is entry
    assert kwargs == {
        "data": {
            "gateway_kind": M22401,
            "portal_url": CONST.DEFAULT_PORTAL_URL,
        },
        "version": 2,
        "minor_version": 2,
    }
    assert "options" not in kwargs
    assert entry.options is options
    assert entry.options["panel_audio"] is False


@pytest.mark.parametrize(
    ("version", "minor_version", "data", "expected"),
    [
        pytest.param(
            2,
            2,
            {"gateway_kind": MRANGE},
            True,
            id="already-current",
        ),
        pytest.param(
            2,
            3,
            {"gateway_kind": MRANGE},
            False,
            id="future-version",
        ),
        pytest.param(
            2,
            1,
            {"gateway_kind": "unknown"},
            False,
            id="unknown-kind",
        ),
        pytest.param(
            2,
            1,
            {"gateway_kind": M22401, "device_type": "ip_gateway"},
            False,
            id="conflicting-discriminators",
        ),
    ],
)
def test_async_hook_never_updates_current_or_refused_entries(
    version: int,
    minor_version: int,
    data: dict[str, object],
    expected: bool,
) -> None:
    entry = SimpleNamespace(
        version=version,
        minor_version=minor_version,
        data=data,
        options={"panel_audio": False},
    )

    result, recorder = _run_migration_hook(entry)

    assert result is expected
    assert recorder.calls == []


def test_config_flow_declares_the_target_entry_version() -> None:
    assert CONFIG_FLOW.ABBWelcomeConfigFlow.VERSION == MIGRATION.TARGET_VERSION
    assert (
        CONFIG_FLOW.ABBWelcomeConfigFlow.MINOR_VERSION
        == MIGRATION.TARGET_MINOR_VERSION
    )


def test_options_flow_round_trip_preserves_hidden_options() -> None:
    entry = SimpleNamespace(
        options={
            "panel_audio": False,
            "future_hidden_option": "keep-me",
            CONST.CONF_UNLOCK_STRATEGY: CONST.UNLOCK_STRATEGY_HYBRID,
        }
    )
    flow = CONFIG_FLOW.ABBWelcomeOptionsFlow(entry)
    flow.async_create_entry = lambda *, title, data: {
        "type": "create_entry",
        "title": title,
        "data": data,
    }

    result = asyncio.run(
        flow.async_step_init(
            {CONST.CONF_UNLOCK_STRATEGY: CONST.UNLOCK_STRATEGY_STANDARD}
        )
    )

    assert result["data"]["panel_audio"] is False
    assert result["data"]["future_hidden_option"] == "keep-me"
    assert (
        result["data"][CONST.CONF_UNLOCK_STRATEGY]
        == CONST.UNLOCK_STRATEGY_STANDARD
    )

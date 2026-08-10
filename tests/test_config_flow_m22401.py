"""Offline tests for the M22401-W config flow.

The invariants that matter here:

* the flow never touches the gateway admin CGI (the M22401-W has none);
* no MyBuildings client slot is consumed before the local SIP probe passes;
* an empty discovery falls back to manual UUID entry without re-enrolling;
* the UUID the user picked is exactly the connect event's destination.
"""

from __future__ import annotations

import asyncio
import ssl
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from conftest import FakeHass, load_modules

MODULES = load_modules("config_flow", "const")
FLOW_MODULE = MODULES["config_flow"]
CONST = MODULES["const"]

STATION_UUID = "8d24f178-9c41-4aed-97e1-6008bb6aef82"

USER_INPUT = {
    CONST.CONF_ABB_USERNAME: "person@example.invalid",
    CONST.CONF_ABB_PASSWORD: "portal-secret",
    CONST.CONF_GATEWAY_IP: "192.0.2.10",
    CONST.CONF_GATEWAY_UUID_OVERRIDE: "",
}

M22401_ENTRY_KEYS = {
    "gateway_ip",
    "gateway_kind",
    "portal_url",
    "sip_username",
    "sip_password",
    "sip_domain",
    "doors",
    "gateway_uuid",
    "own_portal_uuid",
    "client_name",
    "private_key_pem",
    "certificate_pem",
    "gateway_client_type",
}


def _make_flow() -> object:
    flow = FLOW_MODULE.ABBWelcomeConfigFlow()
    flow.hass = FakeHass()
    return flow


def _enroll_patches(**overrides):
    """Patch the whole portal surface the M22401 flow may reach."""
    defaults = {
        "_sip_reachable": MagicMock(return_value=True),
        "generate_keypair_and_csr": MagicMock(
            return_value=(b"key", b"csr", object())
        ),
        "resolve_portal_url": MagicMock(return_value="https://portal"),
        "request_certificate": MagicMock(return_value=b"cert"),
        "derive_identity": MagicMock(
            return_value={
                "sip_username": "sip-user",
                "fingerprint_sha1": "A" * 40,
                "own_portal_uuid": "client-uuid",
            }
        ),
        "compute_integrity_code": MagicMock(
            return_value=("1234ABCD", "1234 ABCD")
        ),
        "latest_acl_cursor": MagicMock(
            return_value=("baseline-event", "2026-08-08T10:00:00Z")
        ),
        # The M22401-W has no admin CGI: touching either helper is a bug.
        "gateway_local_info": MagicMock(
            side_effect=AssertionError("gateway CGI must not be touched")
        ),
        "gateway_authorize": MagicMock(
            side_effect=AssertionError("gateway CGI must not be touched")
        ),
        "discover_gateway_candidates": MagicMock(
            return_value=[
                {"uuid": STATION_UUID, "name": "Casa", "type": "welcome-panel"}
            ]
        ),
        "send_connect_event": MagicMock(return_value="event-id"),
        "poll_acl_update": MagicMock(return_value="acl-payload"),
        "parse_acl_update": MagicMock(
            return_value=(
                "sip-password",
                "sip.example.invalid",
                [
                    {
                        "name": "Posto esterno 1-1",
                        "address": "sip:100000001@sip.example.invalid",
                        "station_id": "100000001",
                        "type": "1",
                    }
                ],
            )
        ),
    }
    defaults.update(overrides)
    mocks = {}
    patchers = []
    for name, mock in defaults.items():
        patchers.append(patch.object(FLOW_MODULE, name, mock))
        mocks[name] = mock

    class _Stack:
        def __enter__(self):
            for p in patchers:
                p.start()
            return mocks

        def __exit__(self, *exc):
            for p in patchers:
                p.stop()
            return False

    return _Stack()


def test_user_menu_offers_both_hardware_paths() -> None:
    flow = _make_flow()
    result = asyncio.run(flow.async_step_user())
    assert result["type"] == "menu"
    assert result["menu_options"] == ["mrange", "m22401"]


def test_m22401_options_expose_media_controls_but_hide_unlock() -> None:
    entry = SimpleNamespace(
        data={CONST.CONF_GATEWAY_KIND: CONST.GATEWAY_KIND_M22401},
        options={"panel_audio": False},
    )
    flow = FLOW_MODULE.ABBWelcomeOptionsFlow(entry)
    flow.async_show_form = lambda *, step_id, data_schema: {
        "step_id": step_id,
        "data_schema": data_schema,
    }

    result = asyncio.run(flow.async_step_init())

    assert result["step_id"] == "init"
    schema = getattr(result["data_schema"], "schema", result["data_schema"])
    assert set(schema) == {
        CONST.CONF_LAN_RTSP_HOST,
        CONST.CONF_LAN_RTSP_PORT,
        CONST.CONF_ALLOW_PICKUP,
        CONST.CONF_PANEL_AUDIO,
    }
    assert CONST.CONF_UNLOCK_STRATEGY not in schema


def test_m22401_options_preserve_disabled_panel_audio_when_omitted() -> None:
    entry = SimpleNamespace(
        data={CONST.CONF_GATEWAY_KIND: CONST.GATEWAY_KIND_M22401},
        options={CONST.CONF_PANEL_AUDIO: False},
    )
    flow = FLOW_MODULE.ABBWelcomeOptionsFlow(entry)
    flow.async_create_entry = lambda *, title, data: {
        "type": "create_entry",
        "title": title,
        "data": data,
    }

    result = asyncio.run(
        flow.async_step_init(
            {
                CONST.CONF_LAN_RTSP_HOST: " 192.0.2.20 ",
                CONST.CONF_LAN_RTSP_PORT: 8554,
                CONST.CONF_ALLOW_PICKUP: True,
            }
        )
    )

    assert result["type"] == "create_entry"
    assert result["data"][CONST.CONF_PANEL_AUDIO] is False
    assert result["data"][CONST.CONF_LAN_RTSP_HOST] == "192.0.2.20"
    assert result["data"][CONST.CONF_LAN_RTSP_PORT] == 8554
    assert CONST.CONF_UNLOCK_STRATEGY not in result["data"]


def test_full_flow_creates_entry_without_touching_gateway_cgi() -> None:
    flow = _make_flow()
    with _enroll_patches() as mocks:
        result = asyncio.run(flow.async_step_m22401(dict(USER_INPUT)))
        assert result["type"] == "form"
        assert result["step_id"] == "m22401_select_device"

        result = asyncio.run(
            flow.async_step_m22401_select_device({"gateway_uuid": STATION_UUID})
        )
        assert result["type"] == "form"
        assert result["step_id"] == "confirm"

        # The selected uuid is exactly the connect event's destination.
        mocks["send_connect_event"].assert_called_once_with(
            "https://portal", b"cert", b"key", STATION_UUID, "client-uuid",
            "1234ABCD",
        )

        result = asyncio.run(flow.async_step_confirm({"confirm": True}))

    assert result["type"] == "create_entry"
    data = result["data"]
    assert set(data) == M22401_ENTRY_KEYS
    assert data[CONST.CONF_GATEWAY_KIND] == CONST.GATEWAY_KIND_M22401
    assert "gateway_admin_password" not in data
    assert data["gateway_client_type"] == "welcome-panel"
    assert data["gateway_uuid"] == STATION_UUID
    assert data["doors"] == [
        {
            "name": "Posto esterno 1-1",
            "address": "sip:100000001@sip.example.invalid",
            "station_id": "100000001",
            "body": "1",
            "index": 0,
            "type": "1",
        }
    ]
    mocks["gateway_local_info"].assert_not_called()
    mocks["gateway_authorize"].assert_not_called()
    # The long (app-side) ACL polling window applies.
    assert mocks["poll_acl_update"].call_args.args[4] == (
        FLOW_MODULE.POLL_ATTEMPTS_MANUAL
    )
    assert mocks["poll_acl_update"].call_args.kwargs == {
        "baseline_event_id": "baseline-event",
        "baseline_timestamp": "2026-08-08T10:00:00Z",
    }


def test_unreachable_sip_port_does_not_enrol() -> None:
    """The real invariant behind the old IP pin: no cloud slot is consumed
    before the local checks pass."""
    flow = _make_flow()
    with _enroll_patches(
        _sip_reachable=MagicMock(return_value=False)
    ) as mocks:
        result = asyncio.run(flow.async_step_m22401(dict(USER_INPUT)))
    assert result["type"] == "form"
    assert result["step_id"] == "m22401"
    assert result["errors"] == {"base": "cannot_connect_sip"}
    mocks["request_certificate"].assert_not_called()
    mocks["send_connect_event"].assert_not_called()


def test_sip_probe_requires_a_completed_tls_handshake() -> None:
    raw_context = MagicMock()
    raw_socket = MagicMock()
    raw_context.__enter__.return_value = raw_socket
    tls_context = MagicMock()
    tls_socket_context = MagicMock()
    tls_context.wrap_socket.return_value = tls_socket_context

    with (
        patch.object(
            FLOW_MODULE.socket, "create_connection", return_value=raw_context
        ) as connect,
        patch.object(
            FLOW_MODULE.ssl, "SSLContext", return_value=tls_context
        ),
    ):
        assert FLOW_MODULE._sip_reachable("192.0.2.10", timeout=1.5)

    connect.assert_called_once_with(
        ("192.0.2.10", CONST.SIP_PORT_TLS), timeout=1.5
    )
    tls_context.wrap_socket.assert_called_once_with(
        raw_socket, server_hostname=None
    )
    tls_socket_context.__enter__.assert_called_once_with()


def test_sip_probe_rejects_a_tcp_port_that_is_not_sip_tls() -> None:
    raw_context = MagicMock()
    raw_context.__enter__.return_value = MagicMock()
    tls_context = MagicMock()
    tls_context.wrap_socket.side_effect = ssl.SSLError("not TLS")

    with (
        patch.object(
            FLOW_MODULE.socket, "create_connection", return_value=raw_context
        ),
        patch.object(
            FLOW_MODULE.ssl, "SSLContext", return_value=tls_context
        ),
    ):
        assert not FLOW_MODULE._sip_reachable("192.0.2.10")


def test_empty_discovery_falls_back_to_manual_uuid_without_reenrolling() -> None:
    flow = _make_flow()
    with _enroll_patches(
        discover_gateway_candidates=MagicMock(return_value=[])
    ) as mocks:
        result = asyncio.run(flow.async_step_m22401(dict(USER_INPUT)))
        assert result["type"] == "form"
        assert result["step_id"] == "m22401_manual_uuid"
        assert result["errors"] == {}

        result = asyncio.run(
            flow.async_step_m22401_manual_uuid({"gateway_uuid": "not-a-uuid"})
        )
        assert result["step_id"] == "m22401_manual_uuid"
        assert result["errors"] == {"gateway_uuid": "invalid_uuid"}

        result = asyncio.run(
            flow.async_step_m22401_manual_uuid({"gateway_uuid": STATION_UUID})
        )
        assert result["type"] == "form"
        assert result["step_id"] == "confirm"

    assert mocks["request_certificate"].call_count == 1
    assert mocks["send_connect_event"].call_args.args[3] == STATION_UUID


def test_discovery_never_offers_our_own_client() -> None:
    """Live regression (2026-08-08): discovery listed the just-enrolled
    client; selecting it made the connect event self-addressed and the
    station never saw the pairing request."""
    flow = _make_flow()
    with _enroll_patches(
        discover_gateway_candidates=MagicMock(
            return_value=[
                # own_portal_uuid of the freshly enrolled client
                {"uuid": "client-uuid", "name": "ha-1786184432", "type": ""},
                {"uuid": STATION_UUID, "name": "Casa", "type": "welcome-panel"},
            ]
        )
    ):
        result = asyncio.run(flow.async_step_m22401(dict(USER_INPUT)))
    assert result["step_id"] == "m22401_select_device"
    assert [c["uuid"] for c in flow._discovery_candidates] == [STATION_UUID]


def test_discovery_with_only_our_own_client_falls_back_to_manual() -> None:
    flow = _make_flow()
    with _enroll_patches(
        discover_gateway_candidates=MagicMock(
            return_value=[{"uuid": "client-uuid", "name": "ha-1", "type": ""}]
        )
    ) as mocks:
        result = asyncio.run(flow.async_step_m22401(dict(USER_INPUT)))
        assert result["step_id"] == "m22401_manual_uuid"
    assert mocks["request_certificate"].call_count == 1


def test_invalid_portal_credentials_surface_as_invalid_auth() -> None:
    flow = _make_flow()
    portal_error = MODULES["config_flow"].PortalError
    with _enroll_patches(
        request_certificate=MagicMock(
            side_effect=portal_error(
                "Portal authentication failed (HTTP 401) — check credentials"
            )
        )
    ):
        result = asyncio.run(flow.async_step_m22401(dict(USER_INPUT)))
    assert result["step_id"] == "m22401"
    assert result["errors"] == {"base": "invalid_auth"}

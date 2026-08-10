"""Regression fence: the 83341/83342 mrange pairing path stays intact."""

from __future__ import annotations

import asyncio
from unittest.mock import patch

from conftest import load_modules


def test_83342_pairing_regression_keeps_cgi_and_mrange_entry_kind() -> None:
    modules = load_modules("config_flow", "const")
    flow_module = modules["config_flow"]
    const = modules["const"]
    flow = flow_module.ABBWelcomeConfigFlow()
    flow._username = "person@example.invalid"
    flow._password = "portal-secret"
    flow._gateway_ip = "192.0.2.42"
    flow._gateway_password = "admin-secret"

    with (
        patch.object(
            flow_module,
            "generate_keypair_and_csr",
            return_value=(b"key", b"csr", object()),
        ),
        patch.object(flow_module, "resolve_portal_url", return_value="https://portal"),
        patch.object(flow_module, "request_certificate", return_value=b"cert"),
        patch.object(
            flow_module,
            "derive_identity",
            return_value={
                "sip_username": "sip-user",
                "fingerprint_sha1": "A" * 40,
                "own_portal_uuid": "client-uuid",
            },
        ),
        patch.object(
            flow_module,
            "gateway_local_info",
            return_value={"uuid": "gateway-uuid", "portalname": "83342"},
        ) as gateway_info,
        patch.object(
            flow_module,
            "compute_integrity_code",
            return_value=("1234ABCD", "1234 ABCD"),
        ),
        patch.object(
            flow_module,
            "latest_acl_cursor",
            return_value=("baseline-event", "2026-08-08T10:00:00Z"),
        ),
        patch.object(flow_module, "send_connect_event") as connect,
    ):
        flow._do_pairing_setup()

    gateway_info.assert_called_once_with("192.0.2.42", "admin-secret")
    connect.assert_called_once()
    flow._sip_password = "sip-password"
    flow._sip_domain = "sip.example.invalid"
    flow._doors = []
    result = asyncio.run(flow.async_step_confirm({"confirm": True}))
    assert result["data"][const.CONF_GATEWAY_KIND] == const.GATEWAY_KIND_MRANGE
    assert result["data"][const.CONF_PORTAL_URL] == "https://portal"

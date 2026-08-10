"""Characterize how ACL door discovery differs between gateway profiles."""

from __future__ import annotations

import asyncio
import base64
from unittest.mock import patch

from conftest import FakeHass, load_modules
from cryptography.hazmat.primitives.asymmetric import padding

MODULES = load_modules("config_flow", "gateway_profile", "portal")
FLOW_MODULE = MODULES["config_flow"]
PROFILES = MODULES["gateway_profile"]
PORTAL = MODULES["portal"]


def _flow_for(step_id: str) -> object:
    flow = FLOW_MODULE.ABBWelcomeConfigFlow()
    flow.hass = FakeHass()
    flow._profile = PROFILES.get_gateway_profile_for_step(step_id)
    flow._portal_url = "https://portal.example.invalid"
    flow._cert_pem = b"certificate"
    flow._private_key_pem = b"private-key"
    flow._own_uuid = "own-client"
    flow._gateway_uuid = "gateway-client"
    flow._gateway_ip = "192.0.2.10"
    flow._sip_username = "sip-user"
    return flow


def _poll_with_empty_acl(flow: object) -> dict:
    with (
        patch.object(FLOW_MODULE, "poll_acl_update", return_value="acl-payload"),
        patch.object(
            FLOW_MODULE,
            "parse_acl_update",
            return_value=("sip-password", "sip.example.invalid", []),
        ),
    ):
        return asyncio.run(flow.async_step_poll_acl())


def test_acl_parser_returns_credentials_when_no_doors_are_present() -> None:
    private_pem, _csr, private_key = PORTAL.generate_keypair_and_csr(
        "test@example.invalid"
    )
    encrypted_password = private_key.public_key().encrypt(
        b"sip-password", padding.PKCS1v15()
    )
    payload = (
        base64.b64encode(encrypted_password).decode()
        + "\n[network]\ndomain=sip.example.invalid\n"
    )

    password, domain, doors = PORTAL.parse_acl_update(payload, private_pem)

    assert password == "sip-password"
    assert domain == "sip.example.invalid"
    assert doors == []


def test_m22401_accepts_empty_acl_and_continues_to_confirmation() -> None:
    flow = _flow_for("m22401")
    assert flow._profile.supports(
        PROFILES.GatewayCapability.INVITE_DOOR_DISCOVERY
    )

    result = _poll_with_empty_acl(flow)

    assert result["type"] == "form"
    assert result["step_id"] == "confirm"
    assert result["description_placeholders"]["door_count"] == "0"


def test_mrange_rejects_empty_acl_fail_closed() -> None:
    flow = _flow_for("mrange")
    assert not flow._profile.supports(
        PROFILES.GatewayCapability.INVITE_DOOR_DISCOVERY
    )

    result = _poll_with_empty_acl(flow)

    assert result == {"type": "abort", "reason": "acl_parse_failed"}

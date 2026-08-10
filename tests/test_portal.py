"""Offline tests for the ABB portal client."""

from __future__ import annotations

import base64
import json
import unittest
from unittest.mock import MagicMock, patch

import requests
from conftest import load_modules
from cryptography.hazmat.primitives.asymmetric import padding

PORTAL = load_modules("portal")["portal"]


class EventTests(unittest.TestCase):
    def test_discovery_enumerates_and_deduplicates_all_candidates(self) -> None:
        payload = {
            "home-uuid": {"name": "Casa", "type": "welcome-panel"},
            "bnb-uuid": {"name": "B&B", "type": "welcome-panel"},
        }
        encoded = base64.b64encode(json.dumps(payload).encode()).decode()
        with patch.object(
            PORTAL,
            "fetch_events",
            return_value=[{"payload": encoded}, {"payload": encoded}],
        ):
            candidates = PORTAL.discover_gateway_candidates(
                "https://example.invalid", b"cert", b"key"
            )
        self.assertEqual(
            {candidate["uuid"] for candidate in candidates},
            {"home-uuid", "bnb-uuid"},
        )

    def test_acl_search_paginates_and_filters_destination(self) -> None:
        pages = {
            1: [
                {
                    "id": "other",
                    "timestamp": "2026-08-08T10:01:00+00:00",
                    "destination": ["someone-else"],
                    "payload": "eA==",
                }
            ],
            2: [
                {
                    "id": "ours",
                    "timestamp": "2026-08-08T10:00:30+00:00",
                    "destination": ["own-client"],
                    "payload": "eQ==",
                }
            ],
        }

        def fake_fetch(*_args, **kwargs):
            return pages.get(kwargs["page"], [])

        with patch.object(PORTAL, "fetch_events", side_effect=fake_fetch):
            event = PORTAL.find_acl_event(
                "https://example.invalid",
                b"cert",
                b"key",
                "own-client",
                baseline_timestamp="2026-08-08T10:00:00+00:00",
                page_size=1,
            )
        self.assertEqual(event["id"], "ours")

    def test_acl_decryption_and_ini_parser(self) -> None:
        private_pem, _csr, private_key = PORTAL.generate_keypair_and_csr(
            "test@example.invalid"
        )
        encrypted = private_key.public_key().encrypt(
            b"secret-sip-password", padding.PKCS1v15()
        )
        payload = (
            base64.b64encode(encrypted).decode()
            + "\n[network]\ndomain=sip.example.invalid\n"
            + "[outdoorstation_1]\nname=Home door\n"
            + "address=sip:1001@sip.example.invalid\ntype=1\n"
        )
        event = {"payload": base64.b64encode(payload.encode()).decode()}
        password, domain, doors = PORTAL.decode_acl_event(event, private_pem)
        self.assertEqual(password, "secret-sip-password")
        self.assertEqual(domain, "sip.example.invalid")
        self.assertEqual(doors[0]["station_id"], "1001")

    def test_acl_poll_retries_transport_errors_without_enrolling(self) -> None:
        ok_response = MagicMock()
        ok_response.status_code = 200
        ok_response.raise_for_status = MagicMock()
        ok_response.json.return_value = {
            "events": [
                {
                    "destination": ["own-client"],
                    "payload": base64.b64encode(b"acl-payload").decode(),
                }
            ]
        }

        fake_session = MagicMock()
        fake_session.get.side_effect = [
            requests.RequestException("boom"),
            ok_response,
        ]

        with (
            patch.object(PORTAL, "_mtls_session", return_value=(fake_session, [])),
            patch.object(PORTAL.time, "sleep"),
        ):
            result = PORTAL.poll_acl_update(
                "https://example.invalid",
                b"cert",
                b"key",
                "own-client",
                attempts=3,
                interval=0,
            )
        self.assertEqual(result, "acl-payload")
        self.assertEqual(fake_session.get.call_count, 2)


class PortalHttpTests(unittest.TestCase):
    def test_certificate_request_uses_digest_and_never_sends_password_in_json(
        self,
    ) -> None:
        response = MagicMock()
        response.status_code = 201
        response.content = b"-----BEGIN CERTIFICATE-----\nx\n-----END CERTIFICATE-----"
        response.text = response.content.decode()
        with patch.object(PORTAL.requests, "post", return_value=response) as post:
            cert = PORTAL.request_certificate(
                "https://example.invalid",
                "person@example.invalid",
                "secret-password",
                b"csr",
                "Home Assistant M224 PoC",
            )
        self.assertIn(b"BEGIN CERTIFICATE", cert)
        kwargs = post.call_args.kwargs
        self.assertIsInstance(kwargs["auth"], requests.auth.HTTPDigestAuth)
        self.assertNotIn("password", kwargs["json"])

    def test_certificate_401_is_safe_and_explicit(self) -> None:
        response = MagicMock(status_code=401, content=b"sensitive response")
        with patch.object(PORTAL.requests, "post", return_value=response):
            with self.assertRaisesRegex(PORTAL.PortalError, "HTTP 401"):
                PORTAL.request_certificate(
                    "https://example.invalid", "user", "bad", b"csr", "client"
                )

    def test_event_mtls_timeout_is_wrapped_without_retrying_identity(self) -> None:
        session = MagicMock()
        session.get.side_effect = requests.Timeout("secret endpoint")
        with patch.object(PORTAL, "_mtls_session", return_value=(session, [])):
            with self.assertRaisesRegex(PORTAL.PortalError, "Timeout"):
                PORTAL.fetch_events("https://example.invalid", b"cert", b"key")
        session.close.assert_called_once()


class RedactionTests(unittest.TestCase):
    def test_debug_body_redaction(self) -> None:
        raw = json.dumps(
            {
                "password": "pw",
                "payload": "acl",
                "uuid": "8d24f178-9c41-4aed-97e1-6008bb6aef82",
                "account": "person@example.com",
                "sip": "sip:secret@sip.example.com",
            }
        )
        redacted = PORTAL._redact_body(raw)
        for secret in ("pw", "acl", "8d24f178", "person@example.com", "sip:secret@"):
            self.assertNotIn(secret, redacted)


if __name__ == "__main__":
    unittest.main()

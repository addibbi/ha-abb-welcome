"""Security and correlation contracts for the MyBuildings portal client."""

from __future__ import annotations

import json
import logging
import urllib.parse
from unittest.mock import MagicMock, patch

import pytest
import requests
from conftest import load_modules

PORTAL = load_modules("portal")["portal"]


SENSITIVE_VALUES = {
    "id": "event-id-secret-8c42",
    "sender": "sender-secret-4a91",
    "belongsTo": "account-secret-d193",
    "friendlyname": "friendly-secret-a42e",
    "sid": "session-secret-c93f",
    "client-name": "client-secret-b741",
    "username": "private.user@example.invalid",
    "uuid": "8d24f178-9c41-4aed-97e1-6008bb6aef82",
    "payload": "payload-secret-05de",
}


def _assert_values_redacted(rendered: str) -> None:
    """Assert that none of the sentinel values survives sanitization."""
    for field, secret in SENSITIVE_VALUES.items():
        assert secret not in rendered, f"{field} leaked its raw value"


def _render_log_calls(log_mock: object) -> str:
    """Render calls made to ``_log`` exactly as Python logging would."""
    lines: list[str] = []
    for call in log_mock.call_args_list:
        _level, message, *args = call.args
        lines.append(message % tuple(args))
    return "\n".join(lines)


def _response_with_sensitive_request_and_body() -> requests.Response:
    query = {**SENSITIVE_VALUES, "page": "2"}
    request = requests.Request(
        "POST",
        "https://portal.example.invalid/event?" + urllib.parse.urlencode(query),
        headers={
            "Authorization": "Bearer authorization-secret-f812",
            "Cookie": "portal-cookie-secret-6d21",
            "X-Account": SENSITIVE_VALUES["username"],
        },
        json={
            **SENSITIVE_VALUES,
            "nested": [{"payload": SENSITIVE_VALUES["payload"]}],
            "safe": "diagnostic-marker",
        },
    ).prepare()

    response = requests.Response()
    response.request = request
    response.status_code = 200
    response.reason = "OK"
    response.headers = {
        "Set-Cookie": "response-cookie-secret-1234",
        "X-Client": SENSITIVE_VALUES["uuid"],
    }
    response._content = json.dumps(
        {
            **SENSITIVE_VALUES,
            "nested": {"sender": SENSITIVE_VALUES["sender"]},
            "safe": "response-marker",
        }
    ).encode()
    return response


def test_redactors_remove_account_event_and_session_values() -> None:
    """JSON, form data and query strings must share the safe-log contract."""
    json_body = json.dumps(
        {
            **SENSITIVE_VALUES,
            "nested": [{"belongsTo": SENSITIVE_VALUES["belongsTo"]}],
            "safe": "visible-diagnostic",
        }
    )
    redacted_json = PORTAL._redact_body(json_body)
    _assert_values_redacted(redacted_json)
    assert "visible-diagnostic" in redacted_json

    form_body = urllib.parse.urlencode({**SENSITIVE_VALUES, "page": "2"})
    redacted_form = PORTAL._redact_body(form_body)
    _assert_values_redacted(redacted_form)
    assert "page=2" in redacted_form

    url = "https://portal.example.invalid/event?" + form_body + "#fragment-secret"
    redacted_url = PORTAL._redact_url(url)
    _assert_values_redacted(redacted_url)
    assert "page=2" in redacted_url
    assert urllib.parse.urlsplit(redacted_url).fragment == ""


def test_http_trace_never_logs_raw_portal_identity_or_payload() -> None:
    """The complete DEBUG trace must remain safe, not only helper output."""
    response = _response_with_sensitive_request_and_body()

    with (
        patch.object(PORTAL._LOGGER, "isEnabledFor", return_value=True),
        patch.object(PORTAL, "_log") as log,
    ):
        PORTAL._http_trace(response, "contract")

    rendered = _render_log_calls(log)
    _assert_values_redacted(rendered)
    for secret in (
        "authorization-secret-f812",
        "portal-cookie-secret-6d21",
        "response-cookie-secret-1234",
        "fragment-secret",
    ):
        assert secret not in rendered
    assert "diagnostic-marker" in rendered
    assert "response-marker" in rendered
    assert any(call.args[0] == logging.DEBUG for call in log.call_args_list)


def test_gateway_authorize_redacts_client_and_session_identifiers() -> None:
    """The MRANGE approval path must not bypass the shared log redactor."""
    client_name = SENSITIVE_VALUES["friendlyname"]
    sid = SENSITIVE_VALUES["sid"]
    session = MagicMock()
    responses = [
        {"apps": [{"friendlyname": client_name, "state": "unpaired", "sid": sid}]},
        {"result": 1},
        {"result": 1},
    ]

    with (
        patch.object(PORTAL, "_gateway_login", return_value=session),
        patch.object(PORTAL, "_gw_post", side_effect=responses),
        patch.object(PORTAL.time, "sleep"),
        patch.object(PORTAL, "_log") as log,
    ):
        assert (
            PORTAL.gateway_authorize(
                "gateway.example.invalid",
                "admin-secret",
                client_name,
                "integrity-secret",
                request_pause=0,
            )
            == sid
        )

    rendered = _render_log_calls(log)
    assert client_name not in rendered
    assert sid not in rendered
    assert "integrity-secret" not in rendered
    session.close.assert_called_once_with()

    with (
        patch.object(PORTAL, "_gateway_login", return_value=MagicMock()),
        patch.object(PORTAL, "_gw_post", return_value={"apps": []}),
        patch.object(PORTAL.time, "sleep"),
        pytest.raises(PORTAL.GatewayAdminError) as error,
    ):
        PORTAL.gateway_authorize(
            "gateway.example.invalid",
            "admin-secret",
            client_name,
            "integrity-secret",
            request_pause=0,
        )
    assert client_name not in str(error.value)


def _event(
    event_id: str,
    timestamp: str,
    destination: str,
    payload: str = "opaque-payload",
) -> dict[str, object]:
    return {
        "id": event_id,
        "timestamp": timestamp,
        "destination": [destination],
        "payload": payload,
    }


def test_acl_search_does_not_lose_correlated_event_on_busy_account() -> None:
    """The client's post-baseline ACL survives interleaved paginated history."""
    own_client = "own-client-uuid"
    baseline_id = "baseline-event"
    pages = {
        1: [
            _event(f"other-new-{index}", "2026-08-08T10:05:00+00:00", "other")
            for index in range(5)
        ],
        2: [
            _event(f"other-mid-{index}", "2026-08-08T10:04:00+00:00", "other")
            for index in range(5)
        ],
        3: [
            _event("other-near", "2026-08-08T10:03:00+00:00", "other"),
            _event(
                "ours-after-connect",
                "2026-08-08T10:02:00+00:00",
                own_client,
                "expected-acl-envelope",
            ),
            _event("other-near-2", "2026-08-08T10:01:00+00:00", "other"),
            _event(baseline_id, "2026-08-08T10:00:00+00:00", "other"),
            _event("ours-stale", "2026-08-08T09:59:00+00:00", own_client),
        ],
    }
    fetched_pages: list[int] = []

    def fake_fetch(*_args, **kwargs):
        fetched_pages.append(kwargs["page"])
        assert kwargs["event_type"] == PORTAL.EVENT_TYPE_ACL_UPDATE
        assert kwargs["limit"] == 5
        return pages.get(kwargs["page"], [])

    with patch.object(PORTAL, "fetch_events", side_effect=fake_fetch):
        found = PORTAL.find_acl_event(
            "https://portal.example.invalid",
            b"cert",
            b"key",
            own_client,
            baseline_event_id=baseline_id,
            baseline_timestamp="2026-08-08T10:00:00+00:00",
            max_pages=10,
            page_size=5,
        )

    assert found is not None
    assert found["id"] == "ours-after-connect"
    assert found["payload"] == "expected-acl-envelope"
    assert fetched_pages == [1, 2, 3]


def test_acl_search_stops_at_baseline_and_rejects_wrong_destination() -> None:
    """Events for another client and pre-baseline ACLs must not correlate."""
    own_client = "own-client-uuid"
    pages = {
        1: [
            _event(f"other-{index}", "2026-08-08T10:02:00+00:00", "other")
            for index in range(5)
        ],
        2: [
            _event("wrong-destination", "2026-08-08T10:01:00+00:00", "other"),
            _event("other-near", "2026-08-08T10:00:30+00:00", "other"),
            _event("baseline-event", "2026-08-08T10:00:00+00:00", "other"),
            _event("stale-for-us", "2026-08-08T09:59:00+00:00", own_client),
            _event("older-other", "2026-08-08T09:58:00+00:00", "other"),
        ],
        3: [_event("must-not-fetch", "2026-08-08T09:57:00+00:00", own_client)],
    }
    fetched_pages: list[int] = []

    def fake_fetch(*_args, **kwargs):
        fetched_pages.append(kwargs["page"])
        return pages.get(kwargs["page"], [])

    with patch.object(PORTAL, "fetch_events", side_effect=fake_fetch):
        found = PORTAL.find_acl_event(
            "https://portal.example.invalid",
            b"cert",
            b"key",
            own_client,
            baseline_event_id="baseline-event",
            baseline_timestamp="2026-08-08T10:00:00+00:00",
            max_pages=10,
            page_size=5,
        )

    assert found is None
    assert fetched_pages == [1, 2]

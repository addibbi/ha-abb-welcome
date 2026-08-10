"""Config flow for ABB Welcome integration."""

from __future__ import annotations

import logging
import re
import socket
import ssl
import warnings
from functools import partial

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.helpers import selector

from .const import (
    CONF_ABB_PASSWORD,
    CONF_ABB_USERNAME,
    CONF_ALLOW_PICKUP,
    CONF_GATEWAY_IP,
    CONF_GATEWAY_KIND,
    CONF_GATEWAY_UUID_OVERRIDE,
    CONF_LAN_RTSP_HOST,
    CONF_LAN_RTSP_PORT,
    CONF_PANEL_AUDIO,
    CONF_PORTAL_URL,
    CONF_UNLOCK_STRATEGY,
    DEFAULT_ALLOW_PICKUP,
    DEFAULT_LAN_RTSP_PORT,
    DEFAULT_PANEL_AUDIO,
    DEFAULT_UNLOCK_STRATEGY,
    DOMAIN,
    SIP_PORT_TLS,
    UNLOCK_STRATEGIES,
)
from .gateway_profile import (
    GatewayCapability,
    GatewayProfile,
    get_gateway_profile,
    get_gateway_profile_for_step,
    iter_gateway_profiles,
    resolve_gateway_kind,
)
from .portal import (
    GatewayAdminError,
    PortalError,
    compute_integrity_code,
    default_client_name,
    derive_identity,
    discover_gateway_candidates,
    gateway_authorize,
    gateway_local_info,
    generate_keypair_and_csr,
    latest_acl_cursor,
    parse_acl_update,
    poll_acl_update,
    request_certificate,
    resolve_portal_url,
    send_connect_event,
)

_LOGGER = logging.getLogger(__name__)
_LOG_PREFIX = "[abb] "


def _log_info(msg: str, *args: object) -> None:
    _LOGGER.info(_LOG_PREFIX + msg, *args)


def _log_error(msg: str, *args: object) -> None:
    _LOGGER.error(_LOG_PREFIX + msg, *args)


CONF_GATEWAY_PASSWORD = "gateway_password"  # noqa: S105 (config-flow field name)

POLL_ATTEMPTS = 60
POLL_ATTEMPTS_MANUAL = 100  # ~5 minutes — gives user time to click through the gateway UI
POLL_INTERVAL = 3.0

_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)

STEP_USER_DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_ABB_USERNAME): str,
        vol.Required(CONF_ABB_PASSWORD): selector.TextSelector(
            selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
        ),
        vol.Required(CONF_GATEWAY_IP): str,
        vol.Required(CONF_GATEWAY_PASSWORD): selector.TextSelector(
            selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
        ),
        vol.Optional(CONF_GATEWAY_UUID_OVERRIDE, default=""): str,
    }
)


GATEWAY_WEB_PORT = 443


def _gateway_web_reachable(host: str, timeout: float = 5) -> bool:
    """Return whether the gateway web admin is reachable for setup.

    Pairing talks to the gateway admin CGI over HTTPS. SIP reachability is
    important after setup, but probing SIP here can mask the real pairing error
    (for example a broken portalclient.cgi op=6 UUID lookup) with a misleading
    port-5060 message.
    """
    try:
        with socket.create_connection((host, GATEWAY_WEB_PORT), timeout=timeout):
            return True
    except OSError:
        return False


def _sip_reachable(host: str, timeout: float = 5) -> bool:
    """Return whether an indoor station completes a SIP TLS handshake.

    The M22401-W has no web admin; SIP over TLS (5061) is the only local
    surface it exposes, so it is the right liveness probe before pairing.
    """
    try:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        if hasattr(ssl, "TLSVersion"):
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", category=DeprecationWarning)
                context.minimum_version = ssl.TLSVersion.TLSv1
        try:
            context.set_ciphers("DEFAULT:@SECLEVEL=0")
        except ssl.SSLError:
            pass
        if hasattr(ssl, "OP_LEGACY_SERVER_CONNECT"):
            context.options |= ssl.OP_LEGACY_SERVER_CONNECT
        with socket.create_connection(
            (host, SIP_PORT_TLS), timeout=timeout
        ) as raw_socket:
            with context.wrap_socket(raw_socket, server_hostname=None):
                return True
    except (OSError, ssl.SSLError):
        return False


def _profile_reachable(profile: GatewayProfile, host: str) -> bool:
    """Run the local probe selected by the pairing adapter."""
    probes = {
        "https_admin": _gateway_web_reachable,
        "sip_tls": _sip_reachable,
    }
    try:
        probe = probes[profile.pairing_adapter.local_probe]
    except KeyError as err:
        raise ValueError(
            f"Unsupported local probe: {profile.pairing_adapter.local_probe!r}"
        ) from err
    return probe(host)


STEP_M22401_DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_ABB_USERNAME): str,
        vol.Required(CONF_ABB_PASSWORD): selector.TextSelector(
            selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
        ),
        vol.Required(CONF_GATEWAY_IP): str,
        vol.Optional(CONF_GATEWAY_UUID_OVERRIDE, default=""): str,
    }
)


class ABBWelcomeConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle the config flow for ABB Welcome."""

    VERSION = 2
    MINOR_VERSION = 2

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> "ABBWelcomeOptionsFlow":
        return ABBWelcomeOptionsFlow(config_entry)

    def __init__(self) -> None:
        self._username = ""
        self._password = ""
        self._gateway_ip = ""
        self._gateway_password = ""
        self._portal_url = ""
        self._private_key_pem = b""
        self._cert_pem = b""
        self._client_name = ""
        self._sip_username = ""
        self._sip_password = ""
        self._sip_domain = ""
        self._own_uuid = ""
        self._gateway_uuid = ""
        self._gateway_uuid_override = ""
        self._gateway_name = ""
        self._gateway_sid = ""
        self._fingerprint = ""
        self._integrity_eight = ""
        self._integrity_display = ""
        self._doors: list[dict] = []
        self._manual_authorize = False
        self._authorize_error_msg = ""
        # The mrange default keeps the 83341/83342 path byte-identical; the
        # M22401 step overrides it before any entry can be created.
        self._profile = get_gateway_profile_for_step("mrange")
        self._gateway_client_type = ""
        self._discovery_candidates: list[dict[str, str]] = []
        self._pre_connect_error = ""
        self._acl_baseline_event_id = ""
        self._acl_baseline_timestamp = ""
        self._acl_baseline_captured = False

    async def _check_unique(self, gateway_uuid: str) -> ConfigFlowResult | None:
        await self.async_set_unique_id(gateway_uuid)
        self._abort_if_unique_id_configured()
        for entry in self._async_current_entries():
            if entry.data.get(CONF_GATEWAY_IP) == self._gateway_ip:
                return self.async_abort(reason="already_configured")
        return None

    async def async_step_user(
        self, user_input: dict | None = None
    ) -> ConfigFlowResult:
        """Choose which ABB Welcome hardware to pair with."""
        return self.async_show_menu(
            step_id="user",
            menu_options=[profile.config_step for profile in iter_gateway_profiles()],
        )

    async def async_step_mrange(
        self, user_input: dict | None = None
    ) -> ConfigFlowResult:
        """Single-step setup: collect credentials and run pairing end-to-end."""
        errors: dict[str, str] = {}

        if user_input is not None:
            self._username = user_input[CONF_ABB_USERNAME].strip()
            self._password = user_input[CONF_ABB_PASSWORD]
            self._gateway_ip = user_input[CONF_GATEWAY_IP].strip()
            self._gateway_password = user_input[CONF_GATEWAY_PASSWORD]
            uuid_raw = user_input.get(CONF_GATEWAY_UUID_OVERRIDE, "").strip().lower()
            if uuid_raw and not _UUID_RE.fullmatch(uuid_raw):
                errors[CONF_GATEWAY_UUID_OVERRIDE] = "invalid_uuid"
            self._gateway_uuid_override = uuid_raw

            if not errors:
                reachable = await self.hass.async_add_executor_job(
                    _profile_reachable, self._profile, self._gateway_ip
                )
                if not reachable:
                    errors["base"] = "cannot_connect"

            if not errors:
                # Phase 1: portal-side setup + send connect event to gateway.
                # Errors here are unrecoverable (we never put a pending request
                # on the gateway), so they go straight back to the form.
                try:
                    await self.hass.async_add_executor_job(self._do_pairing_setup)
                except GatewayAdminError as err:
                    msg = str(err).lower()
                    if "login failed" in msg:
                        errors["base"] = "gateway_admin_auth_failed"
                    elif "missing uuid" in msg or "op=6" in msg:
                        # Local op=6 lookup failed and user didn't supply an
                        # override. Tell them how to recover.
                        errors["base"] = "gateway_op6_failed"
                    else:
                        _log_error("Gateway admin error during setup: %s", err)
                        errors["base"] = "gateway_admin_failed"
                except PortalError as err:
                    msg = str(err).lower()
                    if "401" in msg or "auth" in msg:
                        errors["base"] = "invalid_auth"
                    elif "no discovery" in msg or "gateway entry" in msg:
                        errors["base"] = "gateway_not_found"
                    else:
                        _log_error("Portal pairing error: %s", err)
                        errors["base"] = "unknown"
                except Exception as err:  # noqa: BLE001
                    _LOGGER.exception("Unexpected portal setup error: %s", err)
                    errors["base"] = "unknown"
                else:
                    # Phase 2: auto-approve on the gateway. By this point the
                    # connect event was successfully sent, so the gateway has
                    # a pending request — recoverable via the manual UI even
                    # if our CGI calls fail.
                    try:
                        await self.hass.async_add_executor_job(
                            self._do_gateway_authorize
                        )
                    except GatewayAdminError as err:
                        msg = str(err).lower()
                        if "login failed" in msg:
                            # Wrong admin password — manual flow can't recover.
                            errors["base"] = "gateway_admin_auth_failed"
                        else:
                            _log_info(
                                "Auto-approve failed (%s); offering manual "
                                "approval via the gateway web UI",
                                err,
                            )
                            self._manual_authorize = True
                            self._authorize_error_msg = str(err)
                            return await self.async_step_manual_authorize()
                    except Exception as err:  # noqa: BLE001
                        _LOGGER.exception(
                            "Unexpected error during auto-approve: %s", err
                        )
                        errors["base"] = "unknown"
                    else:
                        return await self.async_step_poll_acl()

        return self.async_show_form(
            step_id="mrange",
            data_schema=STEP_USER_DATA_SCHEMA,
            errors=errors,
        )

    async def async_step_m22401(
        self, user_input: dict | None = None
    ) -> ConfigFlowResult:
        """Collect credentials and enroll a portal client for an M22401-W."""
        errors: dict[str, str] = {}

        if user_input is not None:
            self._username = user_input[CONF_ABB_USERNAME].strip()
            self._password = user_input[CONF_ABB_PASSWORD]
            self._gateway_ip = user_input[CONF_GATEWAY_IP].strip()
            uuid_raw = user_input.get(CONF_GATEWAY_UUID_OVERRIDE, "").strip().lower()
            if uuid_raw and not _UUID_RE.fullmatch(uuid_raw):
                errors[CONF_GATEWAY_UUID_OVERRIDE] = "invalid_uuid"
            self._gateway_uuid_override = uuid_raw
            self._profile = get_gateway_profile_for_step("m22401")

            if not errors:
                for entry in self._async_current_entries():
                    if entry.data.get(CONF_GATEWAY_IP) == self._gateway_ip:
                        return self.async_abort(reason="already_configured")
                if self._gateway_uuid_override:
                    abort = await self._check_unique(self._gateway_uuid_override)
                    if abort is not None:
                        return abort

            if not errors:
                # Local reachability comes first: request_certificate consumes
                # a MyBuildings client slot, so nothing cloud-side may run
                # until the station answers on its SIP TLS port.
                reachable = await self.hass.async_add_executor_job(
                    _profile_reachable, self._profile, self._gateway_ip
                )
                if not reachable:
                    errors["base"] = "cannot_connect_sip"

            if not errors:
                try:
                    await self.hass.async_add_executor_job(self._do_m22401_enroll)
                except PortalError as err:
                    msg = str(err).lower()
                    if "401" in msg or "auth" in msg:
                        errors["base"] = "invalid_auth"
                    else:
                        _log_error("Portal enrollment error: %s", err)
                        errors["base"] = "unknown"
                except Exception as err:  # noqa: BLE001
                    _LOGGER.exception("Unexpected M22401 enrollment error: %s", err)
                    errors["base"] = "unknown"
                else:
                    if self._gateway_uuid_override:
                        # Some accounts never see their station in discovery
                        # history; the user-supplied UUID skips selection.
                        self._gateway_uuid = self._gateway_uuid_override
                        self._gateway_name = "M22401-W"
                        return await self.async_step_m22401_connect()
                    return await self.async_step_m22401_select_device()

        return self.async_show_form(
            step_id="m22401",
            data_schema=STEP_M22401_DATA_SCHEMA,
            errors=errors,
        )

    def _do_m22401_enroll(self) -> None:
        """Synchronous portal-side enrollment (no gateway CGI involved)."""
        self._client_name = default_client_name()
        priv_pem, csr_pem, _ = generate_keypair_and_csr(self._username)
        self._private_key_pem = priv_pem

        self._portal_url = resolve_portal_url(self._username)
        self._cert_pem = request_certificate(
            self._portal_url,
            self._username,
            self._password,
            csr_pem,
            self._client_name,
        )

        identity = derive_identity(self._cert_pem, self._username)
        self._sip_username = identity["sip_username"]
        self._fingerprint = identity["fingerprint_sha1"]
        self._own_uuid = identity["own_portal_uuid"]
        self._integrity_eight, self._integrity_display = compute_integrity_code(
            self._fingerprint
        )
        self._capture_acl_baseline()

    async def async_step_m22401_select_device(
        self, user_input: dict | None = None
    ) -> ConfigFlowResult:
        """Pick the station among everything the portal account can see.

        Deliberately not filtered by client type: unlike the IP gateway, the
        M22401-W's discovery ``type`` is not a stable, known constant.
        """
        if user_input is not None:
            selected = str(user_input.get("gateway_uuid") or "").strip()
            candidate = next(
                (
                    item
                    for item in self._discovery_candidates
                    if item.get("uuid") == selected
                ),
                None,
            )
            if candidate is not None:
                self._gateway_uuid = selected
                self._gateway_name = candidate.get("name") or "M22401-W"
                self._gateway_client_type = candidate.get("type", "")
                abort = await self._check_unique(self._gateway_uuid)
                if abort is not None:
                    return abort
                return await self.async_step_m22401_connect()

        try:
            candidates = await self.hass.async_add_executor_job(
                discover_gateway_candidates,
                self._portal_url,
                self._cert_pem,
                self._private_key_pem,
            )
        except PortalError as err:
            _log_error("Device discovery failed: %s", err)
            self._pre_connect_error = "discovery_failed"
            return await self.async_step_m22401_manual_uuid()

        # The discovery history also lists portal clients — including the
        # client we just enrolled.  Selecting ourselves would make the
        # connect event self-addressed and the station would never see the
        # pairing request, so never offer our own uuid.
        self._discovery_candidates = [
            item
            for item in candidates
            if item.get("uuid")
            and (
                not self._profile.pairing_adapter.exclude_own_client
                or item["uuid"] != self._own_uuid
            )
        ]

        if not self._discovery_candidates:
            # Do not abort: the enrollment above already consumed a client
            # slot, and a manually supplied UUID can still finish the flow.
            return await self.async_step_m22401_manual_uuid()

        options = [
            {
                "value": item["uuid"],
                "label": (
                    f"{item.get('name') or 'ABB Welcome device'} "
                    f"({item['uuid'][:8]}…{item['uuid'][-4:]})"
                    if len(item["uuid"]) > 13
                    else f"{item.get('name') or 'ABB Welcome device'} "
                    f"({item['uuid']})"
                ),
            }
            for item in self._discovery_candidates
        ]
        schema = vol.Schema(
            {
                vol.Required("gateway_uuid"): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=options,
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
            }
        )
        return self.async_show_form(
            step_id="m22401_select_device",
            data_schema=schema,
        )

    async def async_step_m22401_manual_uuid(
        self, user_input: dict | None = None
    ) -> ConfigFlowResult:
        """Fallback when discovery is empty or unusable: type the UUID.

        The already-enrolled client is reused — retrying here never consumes
        another MyBuildings slot.
        """
        errors: dict[str, str] = {}
        if user_input is None:
            if self._pre_connect_error:
                errors["base"] = self._pre_connect_error
                self._pre_connect_error = ""
        else:
            uuid_raw = str(user_input.get("gateway_uuid") or "").strip().lower()
            if not _UUID_RE.fullmatch(uuid_raw):
                errors["gateway_uuid"] = "invalid_uuid"
            else:
                self._gateway_uuid = uuid_raw
                self._gateway_name = "M22401-W"
                self._gateway_client_type = ""
                abort = await self._check_unique(self._gateway_uuid)
                if abort is not None:
                    return abort
                return await self.async_step_m22401_connect()

        return self.async_show_form(
            step_id="m22401_manual_uuid",
            data_schema=vol.Schema({vol.Required("gateway_uuid"): str}),
            errors=errors,
        )

    async def async_step_m22401_connect(
        self, user_input: dict | None = None
    ) -> ConfigFlowResult:
        """Send the welcome.connect event to the selected station."""
        try:
            await self.hass.async_add_executor_job(
                send_connect_event,
                self._portal_url,
                self._cert_pem,
                self._private_key_pem,
                self._gateway_uuid,
                self._own_uuid,
                self._integrity_eight,
            )
        except PortalError as err:
            _log_error("Connect event failed: %s", err)
            self._pre_connect_error = "unknown"
            return await self.async_step_m22401_manual_uuid()
        except Exception as err:  # noqa: BLE001
            _LOGGER.exception("Unexpected error sending connect event: %s", err)
            self._pre_connect_error = "unknown"
            return await self.async_step_m22401_manual_uuid()

        # The tested M22401 grants its ACL implicitly on the first poll.  Keep
        # the longer window because portal propagation can still be slow, but
        # do not invent an app or touchscreen approval step.
        self._manual_authorize = self._profile.pairing_adapter.implicit_acl
        return await self.async_step_poll_acl()

    async def async_step_m22401_authorize(
        self, user_input: dict | None = None
    ) -> ConfigFlowResult:
        """Resume an older in-progress flow without requiring approval."""
        self._manual_authorize = self._profile.pairing_adapter.implicit_acl
        return await self.async_step_poll_acl()

    def _do_pairing_setup(self) -> None:
        """Synchronous helper for the portal-side setup steps."""
        self._client_name = default_client_name()
        priv_pem, csr_pem, _ = generate_keypair_and_csr(self._username)
        self._private_key_pem = priv_pem

        self._portal_url = resolve_portal_url(self._username)
        self._cert_pem = request_certificate(
            self._portal_url,
            self._username,
            self._password,
            csr_pem,
            self._client_name,
        )

        identity = derive_identity(self._cert_pem, self._username)
        self._sip_username = identity["sip_username"]
        self._fingerprint = identity["fingerprint_sha1"]
        self._own_uuid = identity["own_portal_uuid"]

        # Get the gateway UUID from the gateway itself — the portal's
        # discovery event has a race for brand-new identities. If the user
        # supplied an override (some firmware revisions have a broken
        # portalclient.cgi op=6 — see GitHub issue #1), skip the local
        # lookup entirely and trust the value they pasted in.
        if self._gateway_uuid_override:
            self._gateway_uuid = self._gateway_uuid_override
            self._gateway_name = "ABB Welcome Gateway"
        else:
            gw_info = gateway_local_info(self._gateway_ip, self._gateway_password)
            self._gateway_uuid = gw_info["uuid"]
            self._gateway_name = gw_info.get("portalname") or "ABB Welcome Gateway"

        self._integrity_eight, self._integrity_display = compute_integrity_code(
            self._fingerprint
        )
        self._capture_acl_baseline()
        send_connect_event(
            self._portal_url,
            self._cert_pem,
            self._private_key_pem,
            self._gateway_uuid,
            self._own_uuid,
            self._integrity_eight,
        )

    def _capture_acl_baseline(self) -> None:
        """Capture the account cursor once, before the first connect event."""
        if self._acl_baseline_captured:
            return
        self._acl_baseline_captured = True
        try:
            (
                self._acl_baseline_event_id,
                self._acl_baseline_timestamp,
            ) = latest_acl_cursor(
                self._portal_url,
                self._cert_pem,
                self._private_key_pem,
            )
        except PortalError as err:
            # Destination correlation remains authoritative for the newly
            # enrolled client even if the optional cursor request fails.
            _log_info(
                "Could not capture ACL baseline (%s); continuing with "
                "destination correlation",
                type(err).__name__,
            )

    def _do_gateway_authorize(self) -> None:
        """Approve our pairing on the gateway via its admin CGI."""
        self._gateway_sid = gateway_authorize(
            self._gateway_ip,
            self._gateway_password,
            self._client_name,
            self._integrity_eight,
        )

    async def async_step_manual_authorize(
        self, user_input: dict | None = None
    ) -> ConfigFlowResult:
        """Show manual-approval instructions when auto-approve fails.

        The pairing request is already on the gateway (the portal connect
        event went through), so the user can finish the approval via the
        gateway's own web UI.
        """
        if user_input is not None:
            return await self.async_step_poll_acl()

        return self.async_show_form(
            step_id="manual_authorize",
            data_schema=vol.Schema({}),
            description_placeholders={
                "gateway_ip": self._gateway_ip,
                "client_name": self._client_name,
                "integrity_code": self._integrity_display,
                "error_detail": self._authorize_error_msg or "(no details)",
            },
        )

    async def async_step_poll_acl(
        self, user_input: dict | None = None
    ) -> ConfigFlowResult:
        """Poll for the ACL-update event the gateway pushed after approval."""
        attempts = POLL_ATTEMPTS_MANUAL if self._manual_authorize else POLL_ATTEMPTS
        try:
            poll = partial(
                poll_acl_update,
                self._portal_url,
                self._cert_pem,
                self._private_key_pem,
                self._own_uuid,
                attempts,
                POLL_INTERVAL,
                baseline_event_id=self._acl_baseline_event_id,
                baseline_timestamp=self._acl_baseline_timestamp,
            )
            payload = await self.hass.async_add_executor_job(poll)
        except Exception as err:  # noqa: BLE001
            _LOGGER.exception("ACL polling error: %s", err)
            return self.async_abort(reason="unknown")

        if not payload:
            return self.async_abort(reason="acl_timeout")

        try:
            sip_password, sip_domain, doors_meta = await self.hass.async_add_executor_job(
                parse_acl_update, payload, self._private_key_pem
            )
        except PortalError as err:
            _log_error("ACL parse failed: %s", err)
            return self.async_abort(reason="acl_parse_failed")

        if (
            not doors_meta
            and not self._profile.pairing_adapter.allows_empty_acl_doors
        ):
            _log_error("ACL parse failed: profile requires an outdoor station")
            return self.async_abort(reason="acl_parse_failed")

        self._sip_password = sip_password
        self._sip_domain = sip_domain
        self._doors = []
        for idx, d in enumerate(doors_meta):
            door = {
                "name": d["name"],
                "address": d["address"],
                "station_id": d["station_id"],
                "body": "1",
                "index": idx,
            }
            if d.get("type"):
                door["type"] = d["type"]
            if d.get("can_unlock") is False:
                door["can_unlock"] = False
            self._doors.append(door)

        abort = await self._check_unique(self._gateway_uuid)
        if abort is not None:
            return abort

        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict | None = None
    ) -> ConfigFlowResult:
        """Show discovered doors and create the entry."""
        if user_input is not None:
            data: dict = {
                CONF_GATEWAY_IP: self._gateway_ip,
                CONF_GATEWAY_KIND: self._profile.kind,
                CONF_PORTAL_URL: self._portal_url,
                "sip_username": self._sip_username,
                "sip_password": self._sip_password,
                "sip_domain": self._sip_domain,
                "doors": self._doors,
                "gateway_uuid": self._gateway_uuid,
                "own_portal_uuid": self._own_uuid,
                "client_name": self._client_name,
                "private_key_pem": self._private_key_pem.decode(),
                "certificate_pem": self._cert_pem.decode(),
            }
            if self._profile.pairing_adapter.requires_admin_cgi:
                # Only gateways with a local web admin carry an admin
                # password; every consumer reads this key with .get().
                data["gateway_admin_password"] = self._gateway_password
            else:
                data["gateway_client_type"] = self._gateway_client_type
            return self.async_create_entry(
                title=f"ABB Welcome ({self._gateway_name})",
                data=data,
            )

        door_lines = "\n".join(
            f"- {d['name']} (sip:{d['station_id']}@{self._sip_domain})"
            for d in self._doors
        )
        return self.async_show_form(
            step_id="confirm",
            data_schema=vol.Schema({}),
            description_placeholders={
                "door_count": str(len(self._doors)),
                "door_names": door_lines,
                "sip_username": self._sip_username,
                "sip_domain": self._sip_domain,
            },
        )


class ABBWelcomeOptionsFlow(OptionsFlow):
    """Expose only options supported by the selected gateway profile."""

    def __init__(self, config_entry: ConfigEntry) -> None:
        self._entry = config_entry
        self._profile = get_gateway_profile(
            resolve_gateway_kind(getattr(config_entry, "data", {}))
        )

    async def async_step_init(
        self, user_input: dict | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            data = {**dict(self._entry.options), **dict(user_input)}
            if self._profile.supports(GatewayCapability.VIDEO_STREAM):
                data[CONF_LAN_RTSP_HOST] = str(
                    data.get(CONF_LAN_RTSP_HOST) or ""
                ).strip()
                data[CONF_LAN_RTSP_PORT] = int(
                    data.get(CONF_LAN_RTSP_PORT) or DEFAULT_LAN_RTSP_PORT
                )
            return self.async_create_entry(title="", data=data)

        current = self._entry.options.get(
            CONF_UNLOCK_STRATEGY, DEFAULT_UNLOCK_STRATEGY
        )
        current_rtsp_host = self._entry.options.get(CONF_LAN_RTSP_HOST, "")
        current_rtsp_port = int(
            self._entry.options.get(CONF_LAN_RTSP_PORT, DEFAULT_LAN_RTSP_PORT)
            or DEFAULT_LAN_RTSP_PORT
        )
        current_allow_pickup = bool(
            self._entry.options.get(CONF_ALLOW_PICKUP, DEFAULT_ALLOW_PICKUP)
        )
        current_panel_audio = bool(
            self._entry.options.get(CONF_PANEL_AUDIO, DEFAULT_PANEL_AUDIO)
        )
        fields: dict[vol.Marker, object] = {}
        if self._profile.supports(
            GatewayCapability.CONFIGURABLE_UNLOCK_STRATEGY
        ):
            fields[
                vol.Required(CONF_UNLOCK_STRATEGY, default=current)
            ] = selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=list(UNLOCK_STRATEGIES),
                    translation_key=CONF_UNLOCK_STRATEGY,
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            )
        if self._profile.supports(GatewayCapability.VIDEO_STREAM):
            fields[
                vol.Optional(CONF_LAN_RTSP_HOST, default=current_rtsp_host)
            ] = selector.TextSelector()
            fields[
                vol.Required(CONF_LAN_RTSP_PORT, default=current_rtsp_port)
            ] = vol.All(vol.Coerce(int), vol.Range(min=1024, max=65535))
        if self._profile.supports(GatewayCapability.PICKUP_CONTROL):
            fields[
                vol.Required(CONF_ALLOW_PICKUP, default=current_allow_pickup)
            ] = selector.BooleanSelector()
        if self._profile.supports(GatewayCapability.PANEL_AUDIO_DIAGNOSTIC):
            fields[
                vol.Required(CONF_PANEL_AUDIO, default=current_panel_audio)
            ] = selector.BooleanSelector()
        return self.async_show_form(
            step_id="init", data_schema=vol.Schema(fields)
        )

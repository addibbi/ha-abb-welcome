"""Persistent SIP listener for incoming intercom INVITEs.

Maintains a long-lived REGISTER on the gateway so the integration receives
``INVITE`` messages within tens of milliseconds of someone pressing the
doorbell — much faster than the 30 s cloud-event poll.

The listener runs on its own asyncio task on a dedicated socket and uses a
distinct ``Contact`` URI from :mod:`sip_client`, so unlock requests and
incoming-call notifications coexist as independent SIP bindings on the
gateway.

By default it observes incoming calls without accepting them.  When a
camera consumer opens the stream while a matching INVITE is pending, the
media pipeline can ask this listener to answer that exact call with a
``200 OK`` SDP answer, avoiding the busy/loopback problem caused by
actively dialing the outdoor station while it is already calling us.
``CANCEL`` from the gateway (someone else picked up, or timeout) is
acknowledged properly with ``200 OK`` + ``487 Request Terminated`` so
the dialog closes without leaking transactions.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import ssl
import time
import uuid
import warnings
from asyncio import timeout as async_timeout
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .gateway_profile import MediaProfile
from .intercom_dialer import MediaDescription, ParsedSdp, parse_sdp
from .media_crypto import parse_session_crypto

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

# REGISTER lifetime requested from the gateway.  We refresh at half this
# value to leave headroom for jitter / retries.
DEFAULT_EXPIRES = 600
REFRESH_MARGIN = 60
SIP_CONNECT_TIMEOUT = 10.0
SIP_WRITE_TIMEOUT = 5.0
SIP_CLOSE_TIMEOUT = 2.0

# Reconnect backoff steps (seconds) used after unexpected disconnects.
RECONNECT_BACKOFF = (2, 5, 10, 30, 60)

USER_AGENT = "ABB-Welcome-HA-Listener/1.0"


@dataclass
class IncomingCall:
    """Snapshot of an incoming INVITE."""

    caller_uri: str
    caller_user: str  # extracted user portion of the URI (often the station id)
    call_id: str
    from_header: str
    to_header: str
    via_header: str
    cseq: str
    source_host: str
    raw_invite: bytes
    received_at: float


@dataclass
class AcceptedIncomingCall:
    """A door-station originated INVITE that HA has answered."""

    caller_uri: str
    caller_user: str
    call_id: str
    local_tag: str
    remote_tag: str
    invite_cseq: int
    remote_contact: str
    local_contact: str
    from_header: str
    to_header: str
    remote_sdp: ParsedSdp
    audio_local_port: int
    video_local_port: int
    ack_received: bool = False


@dataclass
class _AcceptedDialog:
    call: AcceptedIncomingCall
    route_set: tuple[str, ...] = ()
    next_local_cseq: int = 1
    ack_received: bool = False
    ack_event: asyncio.Event = field(default_factory=asyncio.Event)
    action_ready_event: asyncio.Event = field(default_factory=asyncio.Event)
    ended_event: asyncio.Event = field(default_factory=asyncio.Event)
    end_reason: str = ""
    action_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


RingCallback = Callable[[IncomingCall], Awaitable[None] | None]
FrameCallback = Callable[[dict[str, Any]], None]
CallEndedCallback = Callable[[str, str], None]
TransactionKey = tuple[str, int, str]

_SDES_INLINE_RE = re.compile(r"(?i)(inline:)[A-Za-z0-9+/=_-]+")
_AUTHORIZATION_LINE_RE = re.compile(
    r"(?im)^(Authorization|Proxy-Authorization):[^\r\n]*"
)
_SENSITIVE_SIP_HEADERS = {"authorization", "proxy-authorization"}
_DIALOG_STATION_ID_RE = re.compile(r"^[A-Za-z0-9_.+\-]{1,64}$")


def _redact_sip_text(value: str) -> str:
    """Redact replayable authentication data and SDES key material."""
    value = _SDES_INLINE_RE.sub(r"\1<redacted>", value)
    return _AUTHORIZATION_LINE_RE.sub(r"\1: <redacted>", value)


def _summarise_frame(frame: "_SipFrame") -> dict[str, Any]:
    """Convert a SIP frame to a JSON-serialisable dict for HA event payloads.

    Structure and byte counts are preserved for diagnostics, while Digest
    authorization responses and ``a=crypto inline:`` key material are removed
    before the event reaches the HA bus or recorder.
    """
    summary: dict[str, Any] = {
        "start_line": frame.start_line,
        "is_response": frame.is_response,
    }
    if frame.is_response:
        summary["status_code"] = frame.status_code
    else:
        summary["method"] = frame.method
        summary["request_uri"] = (
            frame.start_line.split(" ", 2)[1] if " " in frame.start_line else ""
        )

    # Group headers preserving order; multi-valued headers (Via, Route, etc)
    # become lists.  Header names are case-insensitive in SIP, so we
    # canonicalise on first-seen capitalisation.
    headers: dict[str, Any] = {}
    seen_case: dict[str, str] = {}
    for key, value in frame.headers:
        canonical = seen_case.setdefault(key.lower(), key)
        safe_value = (
            "<redacted>"
            if key.lower() in _SENSITIVE_SIP_HEADERS
            else _redact_sip_text(value)
        )
        if canonical in headers:
            current = headers[canonical]
            if isinstance(current, list):
                current.append(safe_value)
            else:
                headers[canonical] = [current, safe_value]
        else:
            headers[canonical] = safe_value
    summary["headers"] = headers

    body_bytes = frame.body
    if body_bytes:
        summary["body"] = _redact_sip_text(
            body_bytes.decode("utf-8", errors="replace")
        )
        summary["body_bytes"] = len(body_bytes)
    else:
        summary["body"] = ""
        summary["body_bytes"] = 0

    # Keep a redacted wire-shaped view. Content-Length and raw_bytes describe
    # the original frame, so this field is diagnostic rather than replayable.
    summary["raw"] = _redact_sip_text(
        frame.raw.decode("utf-8", errors="replace")
    )
    summary["raw_bytes"] = len(frame.raw)
    return summary


# ---------------------------------------------------------------------------
# Low-level SIP helpers (async-friendly).
# ---------------------------------------------------------------------------


def _build_ssl_context() -> ssl.SSLContext:
    """SSL context that tolerates the gateway's old TLS / self-signed cert."""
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
    return context


def _parse_headers(raw: bytes) -> tuple[str, list[tuple[str, str]]]:
    text = raw.decode("utf-8", errors="replace")
    lines = text.split("\r\n")
    start_line = lines[0]
    headers: list[tuple[str, str]] = []
    for line in lines[1:]:
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        headers.append((key.strip(), value.strip()))
    return start_line, headers


def _header(headers: list[tuple[str, str]], name: str) -> str:
    wanted = name.lower()
    for key, value in headers:
        if key.lower() == wanted:
            return value
    return ""


def _all_headers(headers: list[tuple[str, str]], name: str) -> list[str]:
    wanted = name.lower()
    return [v for k, v in headers if k.lower() == wanted]


def _user_from_uri(uri: str) -> str:
    """Extract the 'user' portion of a SIP URI inside <...> or bare."""
    match = re.search(r"sip:([^@>;\s]+)@", uri)
    if match:
        return match.group(1)
    return ""


def _tag_from_header(value: str) -> str:
    match = re.search(r"(?:^|[;\s])tag=([^;>\s]+)", value)
    return match.group(1) if match else ""


def _contact_uri(value: str) -> str:
    match = re.search(r"<([^>]+)>", value)
    if match:
        return match.group(1)
    return value.strip()


def _cseq_number(value: str) -> int:
    try:
        return int(value.split()[0])
    except (IndexError, ValueError):
        return 1


def _transaction_key(
    headers: list[tuple[str, str]],
) -> TransactionKey | None:
    """Return the exact key for a response or client transaction."""
    call_id = _header(headers, "Call-ID").strip()
    parts = _header(headers, "CSeq").split()
    if not call_id or len(parts) != 2:
        return None
    try:
        cseq = int(parts[0])
    except ValueError:
        return None
    if cseq < 0 or not parts[1]:
        return None
    return call_id, cseq, parts[1].upper()


def _split_route_values(value: str) -> list[str]:
    """Split SIP routes without treating commas inside ``<...>`` as separators."""
    values: list[str] = []
    start = 0
    angle_depth = 0
    quoted = False
    escaped = False
    for pos, char in enumerate(value):
        if escaped:
            escaped = False
            continue
        if char == "\\" and quoted:
            escaped = True
            continue
        if char == '"':
            quoted = not quoted
            continue
        if quoted:
            continue
        if char == "<":
            angle_depth += 1
        elif char == ">" and angle_depth:
            angle_depth -= 1
        elif char == "," and angle_depth == 0:
            item = value[start:pos].strip()
            if item:
                values.append(item)
            start = pos + 1
    item = value[start:].strip()
    if item:
        values.append(item)
    return values


def _record_route_set(headers: list[tuple[str, str]]) -> tuple[str, ...]:
    routes: list[str] = []
    for value in _all_headers(headers, "Record-Route"):
        routes.extend(_split_route_values(value))
    return tuple(routes)


def _dialog_target_and_routes(
    remote_target: str,
    route_set: tuple[str, ...],
) -> tuple[str, list[str]]:
    """Build loose- or strict-routed request URI and Route headers."""
    if not route_set:
        return remote_target, []
    first_uri = _contact_uri(route_set[0])
    if re.search(r"(?:^|;)lr(?:[;?>]|$)", first_uri, re.IGNORECASE):
        return remote_target, [f"Route: {route}" for route in route_set]
    return first_uri, [
        *(f"Route: {route}" for route in route_set[1:]),
        f"Route: <{remote_target}>",
    ]


def _request_matches_dialog(
    frame: _SipFrame,
    dialog: _AcceptedDialog,
    *,
    method: str,
) -> bool:
    """Validate tags and the remote CSeq space for an in-dialog request."""
    key = _transaction_key(frame.headers)
    if key is None or key[0] != dialog.call.call_id or key[2] != method:
        return False
    if (
        _tag_from_header(_header(frame.headers, "From"))
        != dialog.call.remote_tag
        or _tag_from_header(_header(frame.headers, "To"))
        != dialog.call.local_tag
    ):
        return False
    if method == "ACK":
        return key[1] == dialog.call.invite_cseq
    return key[1] > dialog.call.invite_cseq


def _granted_expires(frame: _SipFrame, requested: int) -> int:
    """Return the Expires value the registrar actually granted.

    Preference order: the response's ``Expires`` header, then an
    ``expires=`` parameter on a ``Contact`` header.  Falls back to the
    requested value when the registrar echoes nothing.
    """
    value = _header(frame.headers, "Expires").strip()
    if value.isdigit():
        return int(value)
    for contact in _all_headers(frame.headers, "Contact"):
        match = re.search(r"[;\s]expires=(\d+)", contact)
        if match:
            return int(match.group(1))
    return requested


def _refresh_interval(granted: int) -> float:
    """Seconds to wait before refreshing a binding granted for ``granted`` s.

    If the registrar grants less than we asked for (Flexisip may), the
    refresh must happen inside *its* window, or the binding silently dies
    and ring detection stops while everything looks healthy.
    """
    if granted <= 0:
        return float(max(60, DEFAULT_EXPIRES - REFRESH_MARGIN))
    if granted > 2 * REFRESH_MARGIN:
        return float(granted - REFRESH_MARGIN)
    return max(0.1, granted / 2)


@dataclass(frozen=True, slots=True)
class _SelectedPayload:
    """One unambiguous codec selection tied to its SDP media description."""

    description: MediaDescription
    payload_type: int
    rtpmap: str
    fmtp: str | None
    proto: str


_SUPPORTED_RTP_PROTOCOLS = frozenset({"RTP/AVP", "RTP/AVPF"})


def _select_preferred_payload(
    offer: ParsedSdp,
    media: str,
    preferred: tuple[str, ...],
    *,
    allowed_directions: frozenset[str],
) -> _SelectedPayload | None:
    if offer.crypto:
        raise ValueError("session-level crypto is unsupported")
    active_descriptions = [
        desc for desc in offer.medias if desc.media == media and desc.port > 0
    ]
    if len(active_descriptions) > 1:
        raise ValueError(f"incoming {media} media offer is ambiguous")
    matches: list[_SelectedPayload] = []
    for desc in active_descriptions:
        for codec in preferred:
            for pt in desc.payload_types:
                rtpmap = desc.rtpmap.get(pt, "")
                if not rtpmap and pt == 8:
                    rtpmap = "PCMA/8000"
                if codec.casefold() == rtpmap.casefold():
                    proto = (desc.proto or "").upper()
                    if proto not in _SUPPORTED_RTP_PROTOCOLS:
                        raise ValueError(
                            f"incoming {media} media uses unsupported protocol"
                        )
                    direction = (
                        desc.direction or offer.direction or "sendrecv"
                    ).casefold()
                    if direction not in allowed_directions:
                        raise ValueError(
                            f"incoming {media} media has incompatible direction"
                        )
                    matches.append(
                        _SelectedPayload(
                            description=desc,
                            payload_type=pt,
                            rtpmap=rtpmap,
                            fmtp=desc.fmtp.get(pt),
                            proto=proto,
                        )
                    )
                    break
            if matches and matches[-1].description is desc:
                break
    if len(matches) > 1:
        raise ValueError(f"incoming {media} media offer is ambiguous")
    return matches[0] if matches else None


def _preferred_payload(
    offer: ParsedSdp,
    media: str,
    preferred: tuple[str, ...],
) -> tuple[int, str, str | None, str] | None:
    """Return the selected tuple for compatibility with focused helpers."""
    selected = _select_preferred_payload(
        offer,
        media,
        preferred,
        allowed_directions=frozenset({"sendrecv"}),
    )
    if selected is None:
        return None
    return (
        selected.payload_type,
        selected.rtpmap,
        selected.fmtp,
        selected.proto,
    )


def _crypto_attribute_for_media(description: MediaDescription) -> str | None:
    """Return crypto from the exact media description selected for the codec."""
    crypto = parse_session_crypto(description.crypto)
    return crypto.as_sdp_attribute() if crypto is not None else None


def _build_answer_sdp(
    offer: ParsedSdp,
    *,
    username: str,
    media_ip: str,
    audio_port: int,
    video_port: int,
    media_profile: MediaProfile | None = None,
) -> str:
    """Build a conservative SDP answer for an incoming door-station INVITE."""
    audio_codec = media_profile.audio_codec if media_profile else "PCMA/8000"
    video_codec = media_profile.video_codec if media_profile else "H264/90000"
    audio = _select_preferred_payload(
        offer,
        "audio",
        (audio_codec,),
        allowed_directions=frozenset({"sendrecv"}),
    )
    video = _select_preferred_payload(
        offer,
        "video",
        (video_codec,),
        allowed_directions=frozenset({"sendrecv", "sendonly"}),
    )
    if audio is None or video is None:
        raise ValueError("incoming media offer must include PCMA and H264")

    sid = int(time.time() * 1000)
    lines = [
        "v=0",
        f"o={username} {sid} {sid} IN IP4 {media_ip}",
        "s=Talk",
        f"c=IN IP4 {media_ip}",
        "b=AS:380",
        "t=0 0",
    ]

    audio_pt = audio.payload_type
    audio_rtpmap = audio.rtpmap
    audio_proto = audio.proto
    packet_time_ms = media_profile.packet_time_ms if media_profile else 20.0
    lines.extend([
        f"m=audio {audio_port} {audio_proto} {audio_pt}",
        f"a=rtpmap:{audio_pt} {audio_rtpmap or audio_codec}",
        f"a=ptime:{packet_time_ms:g}",
        "a=sendrecv",
    ])
    audio_crypto = _crypto_attribute_for_media(audio.description)
    if audio_crypto is not None:
        lines.append(f"a=crypto:{audio_crypto}")

    video_pt = video.payload_type
    video_rtpmap = video.rtpmap
    video_fmtp = video.fmtp
    video_proto = video.proto
    lines.extend([
        f"m=video {video_port} {video_proto} {video_pt}",
        f"a=rtpmap:{video_pt} {video_rtpmap or video_codec}",
    ])
    if video_fmtp:
        lines.append(f"a=fmtp:{video_pt} {video_fmtp}")
    offered_video_direction = (
        video.description.direction or offer.direction or "sendrecv"
    ).casefold()
    video_direction = (
        "recvonly"
        if offered_video_direction == "sendonly"
        else "sendrecv"
    )
    lines.append(f"a={video_direction}")
    video_crypto = _crypto_attribute_for_media(video.description)
    if video_crypto is not None:
        lines.append(f"a=crypto:{video_crypto}")

    lines.append("")
    return "\r\n".join(lines)


def _parse_challenge(value: str) -> dict[str, str]:
    params: dict[str, str] = {}
    for match in re.finditer(r'(\w+)\s*=\s*"?([^",]+)"?', value):
        params[match.group(1)] = match.group(2)
    return params


def _digest_response(
    username: str,
    password: str,
    method: str,
    uri: str,
    challenge: dict[str, str],
) -> str:
    realm = challenge["realm"]
    nonce = challenge["nonce"]
    qop = challenge.get("qop", "auth")
    opaque = challenge.get("opaque", "")
    ha1 = hashlib.md5(f"{username}:{realm}:{password}".encode()).hexdigest()
    ha2 = hashlib.md5(f"{method}:{uri}".encode()).hexdigest()
    nc = "00000001"
    cnonce = uuid.uuid4().hex[:8]
    response = hashlib.md5(
        f"{ha1}:{nonce}:{nc}:{cnonce}:{qop}:{ha2}".encode()
    ).hexdigest()
    parts = [
        f'Digest username="{username}"',
        f'realm="{realm}"',
        f'nonce="{nonce}"',
        f'uri="{uri}"',
        f'response="{response}"',
        "algorithm=MD5",
        f'cnonce="{cnonce}"',
        f"qop={qop}",
        f"nc={nc}",
    ]
    if opaque:
        parts.append(f'opaque="{opaque}"')
    return ", ".join(parts)


# ---------------------------------------------------------------------------
# Listener.
# ---------------------------------------------------------------------------


class SipListener:
    """Long-lived SIP REGISTER + INVITE observer.

    Lifecycle: :py:meth:`start` schedules a background task that connects to
    the gateway, registers, and reads frames until cancelled.  The task is
    self-healing — disconnects trigger reconnection with exponential
    backoff.  :py:meth:`stop` cancels the task and tears down the socket.
    """

    def __init__(
        self,
        host: str,
        username: str,
        password: str,
        domain: str,
        *,
        port: int = 5061,
        transport: str = "tls",
        media_profile: MediaProfile | None = None,
        on_ring: RingCallback | None = None,
        on_state_change: Callable[[str], None] | None = None,
        on_frame: FrameCallback | None = None,
        on_call_ended: CallEndedCallback | None = None,
    ) -> None:
        if transport not in ("tls", "tcp"):
            raise ValueError("transport must be 'tls' or 'tcp'")
        self.host = host
        self.username = username
        self.password = password
        self.domain = domain
        self.port = port
        self.transport = transport
        self.media_profile = media_profile
        self._on_ring = on_ring
        self._on_state_change = on_state_change
        self._on_frame = on_frame
        self._on_call_ended = on_call_ended

        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._local_ip: str = ""
        self._local_port: int = 0
        self._peer_host: str = ""
        self._reg_cseq: int = 0
        self._state = "stopped"
        # Map Call-ID -> last INVITE frame so CANCEL can echo the right Vias.
        self._open_invites: dict[str, _SipFrame] = {}
        self._accepted_dialogs: dict[str, _AcceptedDialog] = {}
        self._ended_dialog_reasons: dict[str, str] = {}
        self._pending_transactions: dict[
            TransactionKey, asyncio.Future[_SipFrame]
        ] = {}
        self._write_lock = asyncio.Lock()
        self._dialog_lock = asyncio.Lock()

    # ----- Public lifecycle -----

    @property
    def state(self) -> str:
        """Current high-level state: stopped / connecting / registered / disconnected."""
        return self._state

    def pending_call_for_station(self, station_id: str) -> bool:
        """Return whether an unanswered INVITE is pending for this station."""
        station_id = str(station_id or "").strip()
        now = time.time()
        pending = 0
        for call_id, frame in list(self._open_invites.items()):
            if now - self._invite_received_at(frame) > 45:
                self._open_invites.pop(call_id, None)
                self._notify_call_ended(call_id, "invite_expired")
                continue
            pending += 1
            if self._frame_station_id(frame) == station_id:
                return True
        return pending == 1

    async def accept_pending_call(
        self,
        *,
        station_id: str,
        media_ip: str,
        audio_port: int,
        video_port: int,
    ) -> AcceptedIncomingCall | None:
        """Answer a pending door-station INVITE with local RTP ports."""
        async with self._dialog_lock:
            if self._writer is None or self._writer.is_closing():
                return None
            frame = self._pop_pending_invite(station_id)
            if frame is None:
                return None

            call_id = _header(frame.headers, "Call-ID")
            offer = parse_sdp(frame.body)
            try:
                answer = _build_answer_sdp(
                    offer,
                    username=self.username,
                    media_ip=media_ip,
                    audio_port=audio_port,
                    video_port=video_port,
                    media_profile=self.media_profile,
                )
            except ValueError:
                await self._respond(
                    self._writer,
                    frame,
                    488,
                    "Not Acceptable Here",
                )
                self._notify_call_ended(call_id, "unsupported_media")
                raise
            local_tag = uuid.uuid4().hex[:8]
            local_contact = (
                f"<sip:{self.username}@{self._local_ip}:{self._local_port};"
                f"transport={self.transport}>"
            )
            from_header = _header(frame.headers, "From")
            to_header = _header(frame.headers, "To")
            to_with_tag = (
                to_header if ";tag=" in to_header else f"{to_header};tag={local_tag}"
            )
            remote_contact = _contact_uri(_header(frame.headers, "Contact"))
            caller_match = re.search(r"<([^>]+)>", from_header)
            caller_uri = caller_match.group(1) if caller_match else from_header
            accepted = AcceptedIncomingCall(
                caller_uri=caller_uri,
                caller_user=_user_from_uri(caller_uri),
                call_id=call_id,
                local_tag=local_tag,
                remote_tag=_tag_from_header(from_header),
                invite_cseq=_cseq_number(_header(frame.headers, "CSeq")),
                remote_contact=remote_contact,
                local_contact=local_contact,
                from_header=from_header,
                to_header=to_with_tag,
                remote_sdp=offer,
                audio_local_port=audio_port,
                video_local_port=video_port,
            )
            dialog = _AcceptedDialog(
                call=accepted,
                route_set=_record_route_set(frame.headers),
            )
            self._ended_dialog_reasons.pop(call_id, None)
            self._accepted_dialogs[call_id] = dialog
            try:
                await self._respond(
                    self._writer,
                    frame,
                    200,
                    "OK",
                    to_tag=local_tag,
                    extra_headers=[
                        f"Contact: {local_contact}",
                        (
                            "Allow: INVITE, ACK, CANCEL, OPTIONS, MESSAGE, INFO, "
                            "REFER, BYE, NOTIFY, PRACK, UPDATE, SUBSCRIBE"
                        ),
                        "Supported: replaces, outbound",
                        "Content-Type: application/sdp",
                    ],
                    body=answer,
                )
            except asyncio.CancelledError:
                self._finish_accepted_dialog(call_id, "answer_cancelled")
                writer = self._writer
                if writer is not None and not writer.is_closing():
                    writer.close()
                raise
            except Exception:
                self._finish_accepted_dialog(call_id, "answer_failed")
                writer = self._writer
                if writer is not None and not writer.is_closing():
                    writer.close()
                raise
            _LOGGER.info(
                "[abb] Accepted incoming call station=%s call_id=%s "
                "audio_port=%d video_port=%d",
                station_id,
                call_id,
                audio_port,
                video_port,
            )
        try:
            await asyncio.wait_for(dialog.ack_event.wait(), timeout=3.0)
            accepted.ack_received = True
            _LOGGER.info("[abb] Incoming call ACK received call_id=%s", call_id)
        except asyncio.CancelledError:
            cleanup = asyncio.create_task(
                self.hangup_accepted_call(call_id),
                name="abb_cancelled_accept_cleanup",
            )
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                await cleanup
            raise
        except asyncio.TimeoutError:
            _LOGGER.warning(
                "[abb] Incoming call ACK not received within timeout call_id=%s; "
                "closing the unconfirmed dialog",
                call_id,
            )
            await self.hangup_accepted_call(call_id)
            raise TimeoutError("incoming call was not confirmed by ACK")
        if dialog.ended_event.is_set():
            _LOGGER.warning(
                "[abb] Incoming call ended while waiting for ACK call_id=%s reason=%s",
                call_id,
                dialog.end_reason,
            )
            raise RuntimeError("incoming call ended before media setup")
        accepted.ack_received = dialog.ack_received
        dialog.action_ready_event.set()
        return accepted

    async def wait_accepted_call_end(self, call_id: str) -> str:
        """Wait until an accepted incoming call ends; return the end reason."""
        dialog = self._accepted_dialogs.get(call_id)
        if dialog is None:
            return self._ended_dialog_reasons.get(call_id, "not_found")
        await dialog.ended_event.wait()
        return dialog.end_reason or "ended"

    async def unlock_accepted_call(
        self,
        station_id: str,
        body: str = "1",
        timeout: float = 3.0,
    ) -> bool | None:
        """Send one unlock MESSAGE on the matching confirmed incoming dialog.

        ``None`` is reserved for a genuinely absent matching dialog. ``False``
        means the dialog existed but the command was rejected, ambiguous, or
        uncertain; callers must never follow that outcome with another command.
        """
        station_id = str(station_id or "").strip()
        body = str(body)
        if (
            not _DIALOG_STATION_ID_RE.fullmatch(station_id)
            or not body
            or len(body) > 64
            or "\r" in body
            or "\n" in body
        ):
            return False
        live_dialogs = [
            dialog
            for dialog in self._accepted_dialogs.values()
            if not dialog.ended_event.is_set()
        ]
        if not live_dialogs:
            return None
        matches = [
            dialog
            for dialog in live_dialogs
            if dialog.call.caller_user == station_id
        ]
        if len(live_dialogs) != 1 or len(matches) != 1:
            _LOGGER.warning(
                "[abb] refusing ambiguous accepted-dialog unlock station=%s "
                "live_dialogs=%d matching_dialogs=%d",
                station_id,
                len(live_dialogs),
                len(matches),
            )
            return False
        dialog = matches[0]
        if dialog.action_lock.locked():
            return False

        async with dialog.action_lock:
            if not dialog.action_ready_event.is_set():
                try:
                    await asyncio.wait_for(
                        dialog.action_ready_event.wait(),
                        timeout=max(3.5, timeout),
                    )
                except asyncio.TimeoutError:
                    return False
            if (
                self._accepted_dialogs.get(dialog.call.call_id) is not dialog
                or dialog.ended_event.is_set()
                or not dialog.ack_received
                or not dialog.call.ack_received
            ):
                return False

            reader = self._reader
            writer = self._writer
            if reader is None or writer is None or writer.is_closing():
                return False
            call = dialog.call
            remote_target = call.remote_contact or call.caller_uri
            request_uri, route_headers = _dialog_target_and_routes(
                remote_target,
                dialog.route_set,
            )
            authenticated_from = (
                f"<sip:{self.username}@{self.domain}{self._transport_param()}>;"
                f"tag={call.local_tag}"
            )

            def _headers(cseq: int, auth_header: str = "") -> list[str]:
                branch = "z9hG4bK-" + uuid.uuid4().hex[:12]
                headers = [
                    (
                        f"Via: SIP/2.0/{self.transport.upper()} "
                        f"{self._local_ip}:{self._local_port};"
                        f"branch={branch};rport"
                    ),
                    "Max-Forwards: 70",
                    *route_headers,
                    f"From: {authenticated_from}",
                    f"To: {call.from_header}",
                    f"Call-ID: {call.call_id}",
                    f"CSeq: {cseq} MESSAGE",
                    f"Contact: {call.local_contact}",
                    "Content-Type: text/plain",
                    f"User-Agent: {USER_AGENT}",
                ]
                if auth_header:
                    headers.append(auth_header)
                return headers

            try:
                cseq = dialog.next_local_cseq
                dialog.next_local_cseq += 1
                response = await self._send_transaction(
                    reader,
                    writer,
                    "MESSAGE",
                    request_uri,
                    _headers(cseq),
                    body,
                    timeout,
                )
                if response.status_code in (401, 407):
                    if self._accepted_dialogs.get(call.call_id) is not dialog:
                        return False
                    if response.status_code == 407:
                        challenge_name = "Proxy-Authenticate"
                        auth_name = "Proxy-Authorization"
                    else:
                        challenge_name = "WWW-Authenticate"
                        auth_name = "Authorization"
                    challenge = _header(response.headers, challenge_name)
                    if not challenge.lower().startswith("digest"):
                        return False
                    params = _parse_challenge(challenge[len("Digest"):].strip())
                    if not params.get("realm") or not params.get("nonce"):
                        return False
                    auth = _digest_response(
                        self.username,
                        self.password,
                        "MESSAGE",
                        request_uri,
                        params,
                    )
                    cseq = dialog.next_local_cseq
                    dialog.next_local_cseq += 1
                    response = await self._send_transaction(
                        reader,
                        writer,
                        "MESSAGE",
                        request_uri,
                        _headers(cseq, f"{auth_name}: {auth}"),
                        body,
                        timeout,
                    )
                success = 200 <= (response.status_code or 0) < 300
                _LOGGER.info(
                    "[abb] accepted-dialog unlock station=%s call_id=%s "
                    "response=%s",
                    station_id,
                    call.call_id,
                    response.start_line,
                )
                return success
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning(
                    "[abb] accepted-dialog unlock failed or timed out "
                    "station=%s call_id=%s: %s",
                    station_id,
                    call.call_id,
                    err,
                )
                return False

    async def hangup_accepted_call(self, call_id: str) -> None:
        """Send BYE for an incoming call previously accepted by this listener."""
        dialog = self._accepted_dialogs.get(call_id)
        if dialog is None:
            return
        async with dialog.action_lock:
            if self._accepted_dialogs.get(call_id) is not dialog:
                return
            writer = self._writer
            reader = self._reader
            if writer is None or writer.is_closing():
                self._finish_accepted_dialog(call_id, "local_cleanup")
                return
            call = dialog.call
            remote_target = call.remote_contact or call.caller_uri
            target, route_headers = _dialog_target_and_routes(
                remote_target,
                dialog.route_set,
            )
            branch = "z9hG4bK-" + uuid.uuid4().hex[:12]
            cseq = dialog.next_local_cseq
            dialog.next_local_cseq += 1
            headers = [
                (
                    f"Via: SIP/2.0/{self.transport.upper()} "
                    f"{self._local_ip}:{self._local_port};branch={branch};rport"
                ),
                "Max-Forwards: 70",
                *route_headers,
                f"From: {call.to_header}",
                f"To: {call.from_header}",
                f"Call-ID: {call.call_id}",
                f"CSeq: {cseq} BYE",
                f"Contact: {call.local_contact}",
                f"User-Agent: {USER_AGENT}",
            ]
            try:
                if reader is None:
                    await self._send_request(writer, "BYE", target, headers, "")
                else:
                    await self._send_transaction(
                        reader,
                        writer,
                        "BYE",
                        target,
                        headers,
                        "",
                        3.0,
                    )
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug(
                    "[abb] accepted-dialog BYE response was not confirmed "
                    "call_id=%s: %s",
                    call_id,
                    err,
                )
            finally:
                self._finish_accepted_dialog(call_id, "local_bye")
            _LOGGER.info("[abb] Sent BYE for accepted incoming call %s", call_id)

    def start(self, hass: "HomeAssistant" | None = None) -> None:
        """Schedule the listener loop.  Idempotent.

        Pass ``hass`` so the task is registered with HA's task tracking and
        survives the chaotic startup window properly; without it we fall
        back to a bare ``asyncio.create_task`` which can be starved during
        HA boot when many integrations are coming up at once.
        """
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        if hass is not None:
            self._task = hass.async_create_background_task(
                self._main_loop(), name="abb_welcome_sip_listener"
            )
        else:
            self._task = asyncio.create_task(
                self._main_loop(), name="abb_welcome_sip_listener"
            )

    async def stop(self) -> None:
        """Cancel the listener loop and close the socket.

        If we're currently registered, try to send a graceful ``REGISTER``
        with ``Expires: 0`` first so the gateway drops our binding
        immediately instead of keeping a dead Contact in its forking list
        until the original Expires window runs out.  Best-effort — we
        absorb any failure to avoid blocking unload.
        """
        self._stop_event.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=3.0)
            except asyncio.TimeoutError:
                self._task.cancel()
                try:
                    await self._task
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
            self._task = None
        if self._writer is not None:
            try:
                self._writer.close()
                await asyncio.wait_for(
                    self._writer.wait_closed(),
                    timeout=SIP_CLOSE_TIMEOUT,
                )
            except (OSError, ssl.SSLError, asyncio.TimeoutError):
                pass
            self._writer = None
        self._finish_open_invites("listener_stopped")
        for call_id in list(self._accepted_dialogs):
            self._finish_accepted_dialog(call_id, "listener_stopped")
        self._fail_pending_transactions("listener stopped")
        self._set_state("stopped")

    # ----- Internal -----

    def _set_state(self, new_state: str) -> None:
        if new_state != self._state:
            _LOGGER.info("[abb] SIP listener state: %s -> %s", self._state, new_state)
            self._state = new_state
            if self._on_state_change is not None:
                try:
                    self._on_state_change(new_state)
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("on_state_change raised: %s", err)

    async def _main_loop(self) -> None:
        attempt = 0
        while not self._stop_event.is_set():
            try:
                self._set_state("connecting")
                await self._connect_register_and_read()
                attempt = 0  # successful run resets the backoff
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001
                self._set_state("disconnected")
                delay = RECONNECT_BACKOFF[min(attempt, len(RECONNECT_BACKOFF) - 1)]
                _LOGGER.warning(
                    "[abb] SIP listener error (%s); reconnecting in %ds",
                    err, delay,
                )
                attempt += 1
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
                    break  # stop_event fired during sleep
                except asyncio.TimeoutError:
                    continue

    async def _connect_register_and_read(self) -> None:
        ssl_ctx = _build_ssl_context() if self.transport == "tls" else None
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(
                    self.host,
                    self.port,
                    ssl=ssl_ctx,
                ),
                timeout=SIP_CONNECT_TIMEOUT,
            )
        except asyncio.TimeoutError as err:
            raise ConnectionError("SIP listener connection timed out") from err
        self._reader = reader
        self._writer = writer
        try:
            local_ip, local_port = writer.get_extra_info("sockname")[:2]
            peer_name = writer.get_extra_info("peername")
            self._peer_host = str(peer_name[0]) if peer_name else ""
            self._local_ip = local_ip
            self._local_port = local_port
            cseq = 1
            cseq, granted = await self._do_register(
                reader, writer, local_ip, local_port, cseq, DEFAULT_EXPIRES
            )
            self._reg_cseq = cseq
            self._set_state("registered")

            # Schedule periodic re-REGISTER inside the *granted* window.
            refresh_in = _refresh_interval(granted)
            next_refresh = asyncio.get_running_loop().time() + refresh_in

            while True:
                if self._stop_event.is_set():
                    try:
                        await self._deregister()
                    except Exception as err:  # noqa: BLE001
                        _LOGGER.debug(
                            "[abb] deregister on stop failed: %s", err
                        )
                    break
                # Read next frame, but wake up to refresh REGISTER on time.
                now = asyncio.get_running_loop().time()
                timeout = max(1.0, next_refresh - now)
                try:
                    frame = await self._read_frame_or_stop(
                        reader, timeout=timeout
                    )
                except asyncio.TimeoutError:
                    cseq, granted = await self._do_register(
                        reader, writer, local_ip, local_port, cseq + 1, DEFAULT_EXPIRES
                    )
                    self._reg_cseq = cseq
                    refresh_in = _refresh_interval(granted)
                    next_refresh = asyncio.get_running_loop().time() + refresh_in
                    continue

                if frame is None:
                    continue

                await self._dispatch(frame, writer, local_ip, local_port)
        finally:
            self._fail_pending_transactions("listener disconnected")
            self._reader = None
            self._writer = None
            self._peer_host = ""
            self._finish_open_invites("listener_disconnected")
            for call_id in list(self._accepted_dialogs):
                self._finish_accepted_dialog(call_id, "listener_disconnected")
            try:
                writer.close()
                await asyncio.wait_for(
                    writer.wait_closed(),
                    timeout=SIP_CLOSE_TIMEOUT,
                )
            except (OSError, ssl.SSLError, asyncio.TimeoutError):
                pass

    # ----- REGISTER -----

    def _transport_param(self) -> str:
        return f";transport={self.transport}" if self.transport == "tls" else ""

    async def _do_register(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        local_ip: str,
        local_port: int,
        cseq: int,
        expires: int,
    ) -> tuple[int, int]:
        """Send REGISTER and answer its digest challenge (401 or 407).

        Returns ``(last_cseq, granted_expires)``.
        """
        transport = self.transport.upper()
        tparam = self._transport_param()
        reg_uri = f"sip:{self.domain}{tparam}"
        from_tag = uuid.uuid4().hex[:8]
        call_id = uuid.uuid4().hex[:16] + "@" + self.domain
        contact = (
            f"<sip:{self.username}@{local_ip}:{local_port};"
            f"transport={self.transport}>"
        )
        branch = "z9hG4bK-" + uuid.uuid4().hex[:12]

        base_headers = [
            f"Via: SIP/2.0/{transport} {local_ip}:{local_port};branch={branch};rport",
            "Max-Forwards: 70",
            f"From: <sip:{self.username}@{self.domain}{tparam}>;tag={from_tag}",
            f"To: <sip:{self.username}@{self.domain}{tparam}>",
            f"Call-ID: {call_id}",
            f"CSeq: {cseq} REGISTER",
            f"Contact: {contact}",
            f"Expires: {expires}",
            f"User-Agent: {USER_AGENT}",
        ]
        await self._send_request(writer, "REGISTER", reg_uri, base_headers, "")

        frame = await self._read_transaction_response(
            reader,
            writer,
            call_id=call_id,
            cseq=cseq,
            method="REGISTER",
            local_ip=local_ip,
            local_port=local_port,
        )
        if frame.status_code in (401, 407):
            # Flexisip (M22401-W) challenges REGISTER with 407 /
            # Proxy-Authenticate; the mrange gateway uses 401 /
            # WWW-Authenticate.  The realm is taken from each challenge and
            # never cached — Flexisip generates it per client address.
            if frame.status_code == 407:
                challenge_name = "Proxy-Authenticate"
                auth_name = "Proxy-Authorization"
            else:
                challenge_name = "WWW-Authenticate"
                auth_name = "Authorization"
            challenge = _header(frame.headers, challenge_name)
            if not challenge.lower().startswith("digest"):
                raise RuntimeError(
                    f"REGISTER {frame.status_code} without Digest challenge: "
                    f"{challenge!r}"
                )
            params = _parse_challenge(challenge[len("Digest"):].strip())
            cseq += 1
            auth = _digest_response(
                self.username, self.password, "REGISTER", reg_uri, params
            )
            new_branch = "z9hG4bK-" + uuid.uuid4().hex[:12]
            base_headers[0] = (
                f"Via: SIP/2.0/{transport} {local_ip}:{local_port};"
                f"branch={new_branch};rport"
            )
            base_headers[5] = f"CSeq: {cseq} REGISTER"
            base_headers.append(f"{auth_name}: {auth}")
            await self._send_request(writer, "REGISTER", reg_uri, base_headers, "")
            frame = await self._read_transaction_response(
                reader,
                writer,
                call_id=call_id,
                cseq=cseq,
                method="REGISTER",
                local_ip=local_ip,
                local_port=local_port,
            )

        if frame.status_code != 200:
            raise RuntimeError(f"REGISTER rejected: {frame.start_line}")
        granted = _granted_expires(frame, expires) if expires > 0 else 0
        if 0 < granted < expires:
            _LOGGER.warning(
                "[abb] registrar granted Expires=%d (requested %d); honoring "
                "the shorter window",
                granted, expires,
            )
        _LOGGER.info(
            "[abb] SIP listener registered as %s on %s:%d (Expires=%d)",
            self.username, self.host, self.port, granted,
        )
        return cseq, granted

    async def _deregister(self) -> None:
        """Send a REGISTER with Expires:0 so the gateway drops our binding now.

        Without this, every restart leaves a stale Contact in the gateway's
        forking list until its Expires window runs out (up to 10 min on the
        reference firmware), causing the gateway to fork incoming INVITEs
        to dead sockets and waste tens of milliseconds per ring.
        """
        if self._reader is None or self._writer is None:
            return
        if not self._local_ip or not self._local_port:
            return
        await self._do_register(
            self._reader,
            self._writer,
            self._local_ip,
            self._local_port,
            self._reg_cseq + 1,
            0,
        )
        _LOGGER.info("[abb] SIP listener de-registered (Expires=0)")

    # ----- Inbound dispatch -----

    def _emit_frame(self, direction: str, frame: "_SipFrame") -> None:
        """Notify the on_frame callback (HA bus) about a frame in either direction."""
        if self._on_frame is None:
            return
        try:
            payload = _summarise_frame(frame)
            payload["direction"] = direction  # "in" or "out"
            payload["received_at"] = time.time()
            self._on_frame(payload)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("[abb] on_frame callback raised: %s", err)

    async def _dispatch(
        self,
        frame: "_SipFrame",
        writer: asyncio.StreamWriter,
        local_ip: str,
        local_port: int,
    ) -> None:
        self._emit_frame("in", frame)
        if frame.is_response:
            if not self._resolve_transaction_response(frame):
                _LOGGER.debug(
                    "[abb] Stray response: %s (CSeq=%s)",
                    frame.start_line,
                    _header(frame.headers, "CSeq"),
                )
            return
        method = frame.method
        if method == "INVITE":
            await self._handle_invite(frame, writer, local_ip, local_port)
        elif method == "OPTIONS":
            await self._respond(writer, frame, 200, "OK")
        elif method == "MESSAGE":
            # Some gateways push status MESSAGEs (e.g. door-open broadcasts).
            # Acknowledge politely.
            _LOGGER.debug("[abb] Inbound MESSAGE: %s", frame.body[:200])
            await self._respond(writer, frame, 200, "OK")
        elif method == "NOTIFY":
            await self._respond(writer, frame, 200, "OK")
        elif method == "CANCEL":
            # 200 OK to the CANCEL itself, then 487 Request Terminated to the
            # original INVITE so the gateway closes the transaction cleanly.
            await self._respond(writer, frame, 200, "OK")
            call_id = _header(frame.headers, "Call-ID")
            invite = self._open_invites.pop(call_id, None)
            if invite is not None:
                await self._respond(
                    writer, invite, 487, "Request Terminated", with_to_tag=True
                )
                self._notify_call_ended(call_id, "cancelled")
            else:
                _LOGGER.info(
                    "[abb] CANCEL for non-pending call_id=%s",
                    _header(frame.headers, "Call-ID"),
                )
        elif method == "BYE":
            call_id = _header(frame.headers, "Call-ID")
            dialog = self._accepted_dialogs.get(call_id)
            if dialog is None or not _request_matches_dialog(
                frame,
                dialog,
                method="BYE",
            ):
                await self._respond(
                    writer,
                    frame,
                    481,
                    "Call/Transaction Does Not Exist",
                )
            else:
                self._finish_accepted_dialog(call_id, "remote_bye")
                await self._respond(writer, frame, 200, "OK")
        elif method == "ACK":
            dialog = self._accepted_dialogs.get(_header(frame.headers, "Call-ID"))
            if dialog is not None and _request_matches_dialog(
                frame,
                dialog,
                method="ACK",
            ):
                dialog.ack_received = True
                dialog.call.ack_received = True
                dialog.ack_event.set()
                dialog.action_ready_event.set()
            elif dialog is not None:
                _LOGGER.warning(
                    "[abb] ignoring ACK with mismatched dialog tags or CSeq "
                    "call_id=%s",
                    dialog.call.call_id,
                )
            # ACKs are fire-and-forget.
        else:
            _LOGGER.debug("[abb] Unhandled SIP method %s", method)

    async def _handle_invite(
        self,
        frame: "_SipFrame",
        writer: asyncio.StreamWriter,
        local_ip: str,
        local_port: int,
    ) -> None:
        from_header = _header(frame.headers, "From")
        caller_uri = re.search(r"<([^>]+)>", from_header)
        caller = caller_uri.group(1) if caller_uri else from_header
        call = IncomingCall(
            caller_uri=caller,
            caller_user=_user_from_uri(caller),
            call_id=_header(frame.headers, "Call-ID"),
            from_header=from_header,
            to_header=_header(frame.headers, "To"),
            via_header=_header(frame.headers, "Via"),
            cseq=_header(frame.headers, "CSeq"),
            source_host=self._peer_host,
            raw_invite=frame.raw,
            received_at=time.time(),
        )
        _LOGGER.info(
            "[abb] Incoming INVITE from %s (call_id=%s)",
            call.caller_uri, call.call_id,
        )

        # Remember the INVITE so we can issue 487 if a CANCEL arrives later.
        self._open_invites[call.call_id] = frame

        # 100 Trying is purely informational — it acknowledges receipt over
        # an unreliable transport and doesn't claim or reject the call.
        # We send no further response: no 180 Ringing, no 200 OK, no 4xx/6xx.
        # That keeps us a silent observer; the gateway continues to fork the
        # INVITE to the indoor stations and other apps without interference.
        await self._respond(writer, frame, 100, "Trying")

        if self._on_ring is not None:
            try:
                result = self._on_ring(call)
                if asyncio.iscoroutine(result):
                    await result
            except Exception as err:  # noqa: BLE001
                _LOGGER.exception("[abb] on_ring callback raised: %s", err)

    async def _write_wire(
        self,
        writer: asyncio.StreamWriter,
        wire: bytes,
    ) -> None:
        """Write one SIP frame with a bounded TLS/TCP drain."""
        try:
            async with self._write_lock:
                writer.write(wire)
                async with async_timeout(SIP_WRITE_TIMEOUT):
                    await writer.drain()
        except TimeoutError as err:
            close = getattr(writer, "close", None)
            if callable(close):
                close()
            raise ConnectionError("SIP listener write timed out") from err

    async def _respond(
        self,
        writer: asyncio.StreamWriter,
        frame: "_SipFrame",
        code: int,
        reason: str,
        *,
        with_to_tag: bool = False,
        to_tag: str | None = None,
        extra_headers: list[str] | None = None,
        body: str = "",
    ) -> None:
        lines = [f"SIP/2.0 {code} {reason}"]
        out_headers: list[tuple[str, str]] = []
        # SIP requires the response to echo Via, From, To, Call-ID and CSeq.
        for via in _all_headers(frame.headers, "Via"):
            lines.append(f"Via: {via}")
            out_headers.append(("Via", via))
        from_value = _header(frame.headers, "From")
        lines.append(f"From: {from_value}")
        out_headers.append(("From", from_value))
        to_value = _header(frame.headers, "To")
        if (with_to_tag or to_tag) and ";tag=" not in to_value:
            to_value = f"{to_value};tag={to_tag or uuid.uuid4().hex[:8]}"
        lines.append(f"To: {to_value}")
        out_headers.append(("To", to_value))
        call_id = _header(frame.headers, "Call-ID")
        lines.append(f"Call-ID: {call_id}")
        out_headers.append(("Call-ID", call_id))
        cseq = _header(frame.headers, "CSeq")
        lines.append(f"CSeq: {cseq}")
        out_headers.append(("CSeq", cseq))
        lines.append(f"User-Agent: {USER_AGENT}")
        out_headers.append(("User-Agent", USER_AGENT))
        if extra_headers:
            for header in extra_headers:
                lines.append(header)
                if ":" in header:
                    key, value = header.split(":", 1)
                    out_headers.append((key.strip(), value.strip()))
        body_bytes = body.encode("utf-8")
        lines.append(f"Content-Length: {len(body_bytes)}")
        out_headers.append(("Content-Length", str(len(body_bytes))))
        lines.append("")
        lines.append(body)
        wire = "\r\n".join(lines).encode("utf-8")
        await self._write_wire(writer, wire)
        self._emit_frame(
            "out",
            _SipFrame(
                start_line=f"SIP/2.0 {code} {reason}",
                headers=out_headers,
                body=body_bytes,
                raw=wire,
            ),
        )

    def _invite_received_at(self, frame: "_SipFrame") -> float:
        try:
            return float(getattr(frame, "_received_at", 0.0))
        except (TypeError, ValueError):
            return 0.0

    def _frame_station_id(self, frame: "_SipFrame") -> str:
        from_header = _header(frame.headers, "From")
        station = _user_from_uri(from_header)
        if station:
            return station
        if " " in frame.start_line:
            return _user_from_uri(frame.start_line.split(" ", 2)[1])
        return ""

    def _pop_pending_invite(self, station_id: str) -> "_SipFrame | None":
        station_id = str(station_id or "").strip()
        now = time.time()
        fallback: _SipFrame | None = None
        for call_id, frame in list(self._open_invites.items()):
            if now - self._invite_received_at(frame) > 45:
                self._open_invites.pop(call_id, None)
                self._notify_call_ended(call_id, "invite_expired")
                continue
            if self._frame_station_id(frame) == station_id:
                return self._open_invites.pop(call_id)
            if fallback is None:
                fallback = frame
        if fallback is not None and len(self._open_invites) == 1:
            call_id = _header(fallback.headers, "Call-ID")
            return self._open_invites.pop(call_id, None)
        return None

    def _finish_accepted_dialog(self, call_id: str, reason: str) -> None:
        dialog = self._accepted_dialogs.pop(call_id, None)
        self._fail_pending_transactions(reason, call_id=call_id)
        self._ended_dialog_reasons[call_id] = reason
        while len(self._ended_dialog_reasons) > 20:
            self._ended_dialog_reasons.pop(next(iter(self._ended_dialog_reasons)))
        if dialog is None:
            return
        dialog.end_reason = reason
        dialog.action_ready_event.set()
        dialog.ended_event.set()
        self._notify_call_ended(call_id, reason)

    def _resolve_transaction_response(self, frame: _SipFrame) -> bool:
        """Route one response to its exact Call-ID/CSeq/method waiter."""
        key = _transaction_key(frame.headers)
        if key is None:
            return False
        future = self._pending_transactions.get(key)
        if future is None:
            return False
        status = frame.status_code or 0
        if 100 <= status < 200:
            return True
        if not future.done():
            future.set_result(frame)
        return True

    def _fail_pending_transactions(
        self,
        reason: str,
        *,
        call_id: str | None = None,
    ) -> None:
        """Fail transactions whose response can no longer arrive."""
        for key, future in list(self._pending_transactions.items()):
            if call_id is not None and key[0] != call_id:
                continue
            self._pending_transactions.pop(key, None)
            if not future.done():
                future.set_exception(ConnectionError(reason))

    def _finish_open_invites(self, reason: str) -> None:
        """Finish every unaccepted INVITE and notify its topology consumer."""
        for call_id in list(self._open_invites):
            self._open_invites.pop(call_id, None)
            self._notify_call_ended(call_id, reason)

    def _notify_call_ended(self, call_id: str, reason: str) -> None:
        if self._on_call_ended is None:
            return
        try:
            self._on_call_ended(call_id, reason)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("[abb] on_call_ended callback raised: %s", err)

    async def _send_request(
        self,
        writer: asyncio.StreamWriter,
        method: str,
        uri: str,
        headers: list[str],
        body: str,
    ) -> None:
        body_bytes = body.encode("utf-8")
        lines = [
            f"{method} {uri} SIP/2.0",
            *headers,
            f"Content-Length: {len(body_bytes)}",
            "",
            body,
        ]
        wire = "\r\n".join(lines).encode("utf-8")
        await self._write_wire(writer, wire)
        # Build a parsed view so on_frame sees a uniform structure.
        parsed_headers: list[tuple[str, str]] = []
        for line in headers:
            if ":" not in line:
                continue
            key, value = line.split(":", 1)
            parsed_headers.append((key.strip(), value.strip()))
        parsed_headers.append(("Content-Length", str(len(body_bytes))))
        self._emit_frame(
            "out",
            _SipFrame(
                start_line=f"{method} {uri} SIP/2.0",
                headers=parsed_headers,
                body=body_bytes,
                raw=wire,
            ),
        )

    async def _send_transaction(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        method: str,
        uri: str,
        headers: list[str],
        body: str,
        timeout: float,
    ) -> _SipFrame:
        """Write once and await the exactly correlated final response."""
        parsed_headers: list[tuple[str, str]] = []
        for header in headers:
            if ":" not in header:
                continue
            key, value = header.split(":", 1)
            parsed_headers.append((key.strip(), value.strip()))
        key = _transaction_key(parsed_headers)
        if key is None or key[2] != method.upper():
            raise ValueError(
                f"{method} transaction lacks exact Call-ID/CSeq headers"
            )
        if self._reader is not reader or self._writer is not writer:
            raise ConnectionError("SIP transaction connection is unavailable")
        if key in self._pending_transactions:
            raise RuntimeError(f"duplicate pending SIP transaction {key!r}")

        future: asyncio.Future[_SipFrame] = (
            asyncio.get_running_loop().create_future()
        )
        self._pending_transactions[key] = future
        try:
            # Register before the write: a fast response cannot outrun the
            # multiplexer even on the local TLS socket.
            await self._send_request(writer, method, uri, headers, body)
            try:
                return await asyncio.wait_for(future, timeout=max(0.01, timeout))
            except asyncio.TimeoutError as err:
                raise TimeoutError(
                    f"{method} transaction timed out "
                    f"call_id={key[0]} cseq={key[1]}"
                ) from err
        finally:
            if self._pending_transactions.get(key) is future:
                self._pending_transactions.pop(key, None)
            if not future.done():
                future.cancel()

    # ----- Frame reader -----

    async def _read_frame(self, reader: asyncio.StreamReader) -> "_SipFrame":
        head = await reader.readuntil(b"\r\n\r\n")
        start_line, headers = _parse_headers(head[:-4])
        cl_match = re.search(rb"Content-Length:\s*(\d+)", head, re.IGNORECASE)
        body = b""
        if cl_match:
            length = int(cl_match.group(1))
            if length > 0:
                body = await reader.readexactly(length)
        frame = _SipFrame(start_line=start_line, headers=headers, body=body, raw=head + body)
        setattr(frame, "_received_at", time.time())
        return frame

    async def _read_frame_or_stop(
        self,
        reader: asyncio.StreamReader,
        *,
        timeout: float,
    ) -> "_SipFrame | None":
        """Read one frame while allowing ``stop()`` to wake the owner loop."""
        read_task = asyncio.create_task(self._read_frame(reader))
        stop_task = asyncio.create_task(self._stop_event.wait())
        try:
            done, _pending = await asyncio.wait(
                {read_task, stop_task},
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if read_task in done:
                return read_task.result()
            if stop_task in done:
                return None
            raise asyncio.TimeoutError
        finally:
            for task in (read_task, stop_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(read_task, stop_task, return_exceptions=True)

    async def _read_transaction_response(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        *,
        call_id: str,
        cseq: int,
        method: str,
        local_ip: str,
        local_port: int,
    ) -> "_SipFrame":
        """Read the correlated final response while servicing SIP requests."""
        expected_cseq = f"{cseq} {method.upper()}"
        while True:
            frame = await self._read_frame(reader)
            if not frame.is_response:
                await self._dispatch(
                    frame, writer, local_ip, local_port
                )
                continue
            self._emit_frame("in", frame)
            if (
                _header(frame.headers, "Call-ID") != call_id
                or _header(frame.headers, "CSeq").upper()
                != expected_cseq.upper()
            ):
                if self._resolve_transaction_response(frame):
                    continue
                _LOGGER.debug(
                    "[abb] Ignoring unrelated SIP response while waiting for "
                    "%s (Call-ID=%s CSeq=%s)",
                    expected_cseq,
                    _header(frame.headers, "Call-ID"),
                    _header(frame.headers, "CSeq"),
                )
                continue
            if 100 <= (frame.status_code or 0) < 200:
                continue
            return frame


@dataclass
class _SipFrame:
    """Parsed SIP message (request or response)."""

    start_line: str
    headers: list[tuple[str, str]]
    body: bytes
    raw: bytes

    @property
    def is_response(self) -> bool:
        return self.start_line.startswith("SIP/2.0 ")

    @property
    def method(self) -> str:
        if self.is_response:
            return ""
        return self.start_line.split(" ", 1)[0].upper()

    @property
    def status_code(self) -> int | None:
        if not self.is_response:
            return None
        parts = self.start_line.split()
        if len(parts) < 2:
            return None
        try:
            return int(parts[1])
        except ValueError:
            return None

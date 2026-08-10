"""Async SIP dialer for outbound surveillance/intercom calls.

This is the *outgoing* counterpart to :mod:`sip_listener`: opens a TLS
connection to the gateway, REGISTERs once, then on demand sends an
INVITE to a chosen outdoor-station SIP URI advertising local UDP RTP
ports.  After the gateway answers 200 OK we ACK and the dialog is
established; ``hangup()`` sends BYE.

Adapted from the standalone prototype (intercom_prototype/backend/sip.py)
to run as a regular asyncio task inside HA.  Single connection per
``IntercomDialer`` instance — one dialer per integration entry is enough.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import socket
import ssl
import time
import uuid
import warnings
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

_LOGGER = logging.getLogger(__name__)

USER_AGENT = "LinphoneAndroid/3.10.9"
DEFAULT_REGISTER_EXPIRES = 600
SIP_CONNECT_TIMEOUT = 10.0
SIP_WRITE_TIMEOUT = 5.0
SIP_CLOSE_TIMEOUT = 2.0
_CAMERA_COUNT_RE = re.compile(r"(?:^|[\s;,])c:(\d+)(?:$|[\s;,])")


@dataclass
class SipFrame:
    start_line: str
    headers: list[tuple[str, str]]
    body: bytes
    raw: bytes

    @property
    def is_response(self) -> bool:
        return self.start_line.startswith("SIP/2.0 ")

    @property
    def status_code(self) -> int | None:
        if not self.is_response:
            return None
        try:
            return int(self.start_line.split()[1])
        except (IndexError, ValueError):
            return None

    @property
    def method(self) -> str:
        if self.is_response:
            return ""
        return self.start_line.split(" ", 1)[0].upper()

    def header(self, name: str) -> str:
        wanted = name.lower()
        for k, v in self.headers:
            if k.lower() == wanted:
                return v
        return ""

    def all_headers(self, name: str) -> list[str]:
        wanted = name.lower()
        return [v for k, v in self.headers if k.lower() == wanted]


def _parse_headers(raw: bytes) -> tuple[str, list[tuple[str, str]]]:
    text = raw.decode("utf-8", errors="replace")
    lines = text.split("\r\n")
    start = lines[0]
    headers: list[tuple[str, str]] = []
    for line in lines[1:]:
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        headers.append((k.strip(), v.strip()))
    return start, headers


def _header_from_lines(headers: list[str], name: str) -> str:
    wanted = name.lower()
    for line in headers:
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        if key.strip().lower() == wanted:
            return value.strip()
    return ""


def _response_matches(
    frame: SipFrame,
    *,
    call_id: str,
    cseq: int,
    method: str,
) -> bool:
    """Match one final/provisional response to an exact SIP transaction."""
    if not frame.is_response or frame.header("Call-ID") != call_id:
        return False
    parts = frame.header("CSeq").split()
    return (
        len(parts) == 2
        and parts[0] == str(cseq)
        and parts[1].upper() == method.upper()
    )


def _split_route_values(value: str) -> list[str]:
    """Split SIP route values without splitting commas inside name-addrs."""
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


def _name_addr_uri(value: str) -> str:
    """Extract one URI from a SIP name-addr or return the stripped value."""
    match = re.search(r"<([^>]+)>", value)
    return (match.group(1) if match else value).strip()


def _uac_route_set(frame: SipFrame) -> tuple[str, ...]:
    """Build the UAC dialog route set from a successful INVITE response."""
    routes: list[str] = []
    for value in frame.all_headers("Record-Route"):
        routes.extend(_split_route_values(value))
    routes.reverse()
    return tuple(routes)


def _dialog_target_and_routes(
    remote_target: str,
    route_set: tuple[str, ...],
) -> tuple[str, list[str]]:
    """Build loose- or strict-routed in-dialog request headers."""
    if not route_set:
        return remote_target, []
    first_uri = _name_addr_uri(route_set[0])
    if re.search(r"(?:^|;)lr(?:[;?>]|$)", first_uri, re.IGNORECASE):
        return remote_target, [f"Route: {route}" for route in route_set]
    return first_uri, [
        *(f"Route: {route}" for route in route_set[1:]),
        f"Route: <{remote_target}>",
    ]


def _valid_dialog_contact(value: str) -> bool:
    """Return whether a remote Contact is safe and usable as a SIP target."""
    return bool(
        value
        and re.fullmatch(r"sips?:[^\s<>\r\n]+", value, re.IGNORECASE)
    )


async def _read_frame(reader: asyncio.StreamReader) -> SipFrame:
    head = await reader.readuntil(b"\r\n\r\n")
    start, headers = _parse_headers(head[:-4])
    cl = re.search(rb"Content-Length:\s*(\d+)", head, re.IGNORECASE)
    body = b""
    if cl:
        n = int(cl.group(1))
        if n:
            body = await reader.readexactly(n)
    return SipFrame(start_line=start, headers=headers, body=body, raw=head + body)


def _parse_challenge(value: str) -> dict[str, str]:
    if value.lower().startswith("digest"):
        value = value[len("digest"):].strip()
    out: dict[str, str] = {}
    for m in re.finditer(r'(\w+)\s*=\s*"?([^",]+)"?', value):
        out[m.group(1)] = m.group(2)
    return out


def _digest(
    username: str, password: str, method: str, uri: str, c: dict[str, str]
) -> str:
    realm = c["realm"]
    nonce = c["nonce"]
    qop = c.get("qop", "auth")
    opaque = c.get("opaque", "")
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


@dataclass
class MediaDescription:
    media: str
    port: int
    proto: str
    payload_types: list[int] = field(default_factory=list)
    connection_ip: str = ""
    rtpmap: dict[int, str] = field(default_factory=dict)
    fmtp: dict[int, str] = field(default_factory=dict)
    crypto: list[str] = field(default_factory=list)
    direction: str = ""  # sendrecv | sendonly | recvonly | inactive


@dataclass
class ParsedSdp:
    session_ip: str = ""
    crypto: list[str] = field(default_factory=list)
    direction: str = ""
    medias: list[MediaDescription] = field(default_factory=list)


def parse_sdp(body: bytes | str) -> ParsedSdp:
    text = body.decode("utf-8", errors="replace") if isinstance(body, bytes) else body
    sdp = ParsedSdp()
    current: MediaDescription | None = None
    for line in text.splitlines():
        if line.startswith("c=") and "IN IP4" in line:
            ip = line.split("IN IP4", 1)[1].strip().split()[0]
            if current is None:
                sdp.session_ip = ip
            else:
                current.connection_ip = ip
        elif line.startswith("m="):
            parts = line[2:].split()
            if len(parts) < 4:
                continue
            current = MediaDescription(
                media=parts[0],
                port=int(parts[1]),
                proto=parts[2],
                payload_types=[int(p) for p in parts[3:] if p.isdigit()],
                connection_ip=sdp.session_ip,
            )
            sdp.medias.append(current)
        elif current is not None and line.startswith("a=rtpmap:"):
            rest = line[len("a=rtpmap:"):]
            try:
                pt_str, enc = rest.split(" ", 1)
                current.rtpmap[int(pt_str)] = enc.strip()
            except ValueError:
                continue
        elif current is not None and line.startswith("a=fmtp:"):
            rest = line[len("a=fmtp:"):]
            try:
                pt_str, params = rest.split(" ", 1)
                current.fmtp[int(pt_str)] = params.strip()
            except ValueError:
                continue
        elif line.startswith("a=crypto:"):
            target_crypto = sdp.crypto if current is None else current.crypto
            target_crypto.append(line[len("a=crypto:"):].strip())
        elif line.startswith("a=") and line[2:].rstrip() in (
            "sendrecv", "sendonly", "recvonly", "inactive"
        ):
            direction = line[2:].rstrip()
            if current is None:
                sdp.direction = direction
            else:
                current.direction = direction
    return sdp


@dataclass
class Door:
    name: str
    address: str
    station_id: str = ""


@dataclass
class CallTarget:
    door: Door
    call_id: str
    created_at: float


@dataclass
class CallState:
    door: Door
    call_id: str
    local_tag: str
    remote_tag: str
    invite_cseq: int
    request_uri: str
    remote_contact: str
    audio_local_port: int
    video_local_port: int
    answer: ParsedSdp
    route_set: tuple[str, ...] = ()


def _ssl_context() -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    if hasattr(ssl, "TLSVersion"):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", category=DeprecationWarning)
            ctx.minimum_version = ssl.TLSVersion.TLSv1
    try:
        ctx.set_ciphers("DEFAULT:@SECLEVEL=0")
    except ssl.SSLError:
        pass
    if hasattr(ssl, "OP_LEGACY_SERVER_CONNECT"):
        ctx.options |= ssl.OP_LEGACY_SERVER_CONNECT
    return ctx


def _build_offer_sdp(
    media_ip: str, audio_port: int, video_port: int, user: str
) -> str:
    """Build a Linphone-like audio+video SDP offer."""
    sid = int(time.time() * 1000)
    return "\r\n".join(
        [
            "v=0",
            f"o={user} {sid} {sid} IN IP4 {media_ip}",
            "s=Talk",
            f"c=IN IP4 {media_ip}",
            "b=AS:380",
            "t=0 0",
            f"m=audio {audio_port} RTP/AVPF 96 9 8 0 18 101",
            "a=rtpmap:96 opus/48000/2",
            "a=fmtp:96 useinbandfec=1",
            "a=rtpmap:9 G722/8000",
            "a=rtpmap:8 PCMA/8000",
            "a=rtpmap:0 PCMU/8000",
            "a=rtpmap:18 G729/8000",
            "a=fmtp:18 annexb=yes",
            "a=rtpmap:101 telephone-event/8000",
            "a=fmtp:101 0-16",
            "a=rtcp-fb:* trr-int 1000",
            "a=rtcp-fb:* ccm tmmbr",
            f"m=video {video_port} RTP/AVPF 96 97",
            "a=rtpmap:96 H264/90000",
            "a=fmtp:96 profile-level-id=42801F",
            "a=rtcp-fb:96 nack pli",
            "a=rtcp-fb:96 ccm fir",
            "a=rtcp-fb:96 ccm tmmbr",
            "a=rtpmap:97 VP8/90000",
            "a=rtcp-fb:97 nack pli",
            "a=rtcp-fb:97 ccm fir",
            "a=rtcp-fb:97 ccm tmmbr",
            "",
        ]
    )


class IntercomDialer:
    """Single-connection async SIP dialer for the outgoing surveillance path."""

    def __init__(
        self,
        host: str,
        username: str,
        password: str,
        domain: str,
        port: int = 5061,
        on_camera_count: Callable[[Door, int, str], None] | None = None,
    ) -> None:
        self.host = host
        self.username = username
        self.password = password
        self.domain = domain
        self.port = port
        self._on_camera_count = on_camera_count

        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._local_ip: str = ""
        self._local_port: int = 0
        self._media_ip: str = ""
        self._cseq: int = 0
        self._call: CallState | None = None
        self._pending_camera_count_target: CallTarget | None = None
        self._registered = False
        self._reader_task: asyncio.Task | None = None
        self._inbound_queue: asyncio.Queue[SipFrame] = asyncio.Queue()
        self._call_end_waiters: dict[str, list[asyncio.Future[str]]] = {}
        self._ended_call_reasons: dict[str, str] = {}
        self._lock = asyncio.Lock()
        self._dialog_action_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()

    def set_camera_count_callback(
        self, callback: Callable[[Door, int, str], None] | None
    ) -> None:
        """Attach camera discovery after the camera platform is ready."""
        self._on_camera_count = callback

    @property
    def media_ip(self) -> str:
        return self._media_ip or self._local_ip

    @property
    def in_call(self) -> bool:
        return self._call is not None

    @property
    def active_call(self) -> CallState | None:
        """Return the current established surveillance call, if any."""
        return self._call

    @property
    def camera_count_target(self) -> CallState | CallTarget | None:
        """Return the call target that should receive a camera-count notice.

        ABB can send `c:N` before the INVITE reaches 200 OK, so `_call` may
        not exist yet.  During that short window, use the pending INVITE target.
        """
        if self._call is not None:
            return self._call
        target = self._pending_camera_count_target
        if target is None:
            return None
        if time.monotonic() - target.created_at > 30:
            self._pending_camera_count_target = None
            return None
        return target

    def _connection_is_usable_locked(self) -> bool:
        if self._writer is None or not self._registered:
            return False
        if self._writer.is_closing():
            return False
        if self._reader_task is None or self._reader_task.done():
            return False
        return True

    async def _reset_connection_locked(self) -> None:
        writer = self._writer
        reader_task = self._reader_task
        active_call_id = self._call.call_id if self._call is not None else ""
        self._reader = None
        self._writer = None
        self._reader_task = None
        self._registered = False
        if active_call_id:
            self._finish_call(active_call_id, "connection_reset")
        else:
            self._call = None
            self._pending_camera_count_target = None
        while True:
            try:
                self._inbound_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
        if reader_task is not None:
            reader_task.cancel()
        if writer is not None:
            try:
                writer.close()
                await asyncio.wait_for(
                    writer.wait_closed(),
                    timeout=SIP_CLOSE_TIMEOUT,
                )
            except Exception:  # noqa: BLE001
                pass
        if reader_task is not None:
            try:
                await reader_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

    async def ensure_connected(self) -> None:
        async with self._lock:
            if self._connection_is_usable_locked():
                return
            await self._reset_connection_locked()
            await self._connect_locked()

    async def _connect_locked(self) -> None:
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(
                    self.host,
                    self.port,
                    ssl=_ssl_context(),
                ),
                timeout=SIP_CONNECT_TIMEOUT,
            )
        except asyncio.TimeoutError as err:
            raise ConnectionError("SIP TLS connection timed out") from err
        self._reader = reader
        self._writer = writer
        sock = writer.get_extra_info("socket")
        self._local_ip, self._local_port = sock.getsockname()[:2]

        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.connect((self.host, 9))
            self._media_ip = probe.getsockname()[0]
        except OSError:
            self._media_ip = self._local_ip
        finally:
            probe.close()

        self._cseq = 1
        self._reader_task = asyncio.create_task(
            self._reader_loop(), name="abb_welcome_dialer_reader"
        )
        try:
            await self._register(DEFAULT_REGISTER_EXPIRES)
            self._registered = True
        except asyncio.CancelledError:
            cleanup = asyncio.create_task(
                self._reset_connection_locked(),
                name="abb_cancelled_dialer_connect_cleanup",
            )
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                await cleanup
            raise
        except Exception:
            await self._reset_connection_locked()
            raise

    async def close(self) -> None:
        async with self._dialog_action_lock:
            await self._shield_cleanup(
                self._close_serialized(),
                name="abb_dialer_close_cleanup",
            )

    async def _close_serialized(self) -> None:
        """Close while the caller owns ``_dialog_action_lock``."""
        async with self._lock:
            if self._call is not None:
                try:
                    await self._hangup_locked()
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("hangup during close failed: %s", err)
            if self._writer is not None and self._registered:
                try:
                    await asyncio.wait_for(self._register(0), timeout=2.0)
                except Exception:  # noqa: BLE001
                    pass
            await self._reset_connection_locked()

    async def wait_call_end(self, call_id: str) -> str:
        """Wait until the active outbound dialog with ``call_id`` ends."""
        call_id = str(call_id or "").strip()
        if not call_id:
            return "unknown"
        reason = self._ended_call_reasons.get(call_id)
        if reason:
            return reason
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[str] = loop.create_future()
        self._call_end_waiters.setdefault(call_id, []).append(fut)
        try:
            return await fut
        finally:
            waiters = self._call_end_waiters.get(call_id)
            if waiters is not None and fut in waiters:
                waiters.remove(fut)
                if not waiters:
                    self._call_end_waiters.pop(call_id, None)

    def _finish_call(self, call_id: str, reason: str) -> None:
        call_id = str(call_id or "").strip()
        if not call_id:
            return
        if self._call is not None and self._call.call_id == call_id:
            self._call = None
        if (
            self._pending_camera_count_target is not None
            and self._pending_camera_count_target.call_id == call_id
        ):
            self._pending_camera_count_target = None
        self._ended_call_reasons[call_id] = reason
        while len(self._ended_call_reasons) > 32:
            self._ended_call_reasons.pop(next(iter(self._ended_call_reasons)))
        for fut in self._call_end_waiters.pop(call_id, []):
            if not fut.done():
                fut.set_result(reason)

    async def _reader_loop(self) -> None:
        assert self._reader is not None
        try:
            while True:
                frame = await _read_frame(self._reader)
                if not frame.is_response:
                    if frame.method in ("OPTIONS", "NOTIFY", "MESSAGE"):
                        if frame.method == "MESSAGE":
                            body = frame.body.decode("utf-8", errors="replace")
                            _LOGGER.info(
                                "[abb] dialer: inbound SIP MESSAGE call_id=%s "
                                "cseq=%s from=%s to=%s body=%r",
                                frame.header("Call-ID"),
                                frame.header("CSeq"),
                                frame.header("From"),
                                frame.header("To"),
                                body[:200],
                            )
                            self._handle_camera_count_message(frame, body)
                        await self._send_response(frame, 200, "OK")
                        continue
                    if frame.method == "BYE":
                        _LOGGER.info(
                            "[abb] dialer: inbound BYE call_id=%s cseq=%s "
                            "from=%s to=%s",
                            frame.header("Call-ID"),
                            frame.header("CSeq"),
                            frame.header("From"),
                            frame.header("To"),
                        )
                        await self._send_response(frame, 200, "OK")
                        self._finish_call(frame.header("Call-ID"), "remote_bye")
                        continue
                elif frame.is_response:
                    cseq = frame.header("CSeq")
                    if cseq.upper().endswith((" INVITE", " BYE")):
                        _LOGGER.info(
                            "[abb] dialer: inbound SIP response %s cseq=%s "
                            "call_id=%s contact=%s to=%s",
                            frame.start_line,
                            cseq,
                            frame.header("Call-ID"),
                            frame.header("Contact"),
                            frame.header("To"),
                        )
                    elif _LOGGER.isEnabledFor(logging.DEBUG):
                        _LOGGER.debug(
                            "[abb] dialer: inbound SIP response %s cseq=%s call_id=%s",
                            frame.start_line,
                            cseq,
                            frame.header("Call-ID"),
                        )
                await self._inbound_queue.put(frame)
        except (asyncio.IncompleteReadError, ConnectionError, asyncio.CancelledError):
            return
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("dialer reader exited: %s", err)

    def _handle_camera_count_message(self, frame: SipFrame, body: str) -> None:
        match = _CAMERA_COUNT_RE.search(body.strip())
        if match is None:
            return
        callback = self._on_camera_count
        call = self._call
        if callback is None or call is None:
            return
        if frame.header("Call-ID") != call.call_id:
            _LOGGER.info(
                "[abb] dialer: ignoring camera count MESSAGE for non-active "
                "call call_id=%s active_call_id=%s body=%r",
                frame.header("Call-ID"), call.call_id, body[:200],
            )
            return
        count = int(match.group(1))
        _LOGGER.info(
            "[abb] dialer: detected camera count=%d for door=%s call_id=%s "
            "from MESSAGE body=%r",
            count, call.door.name, call.call_id, body[:200],
        )
        try:
            callback(call.door, count, body)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("[abb] dialer: camera count callback failed: %s", err)

    async def _await_response(
        self, predicate: Callable[[SipFrame], bool], timeout: float
    ) -> SipFrame:
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise asyncio.TimeoutError("dialer SIP response timeout")
            frame = await asyncio.wait_for(
                self._inbound_queue.get(), timeout=remaining
            )
            if predicate(frame):
                return frame

    async def _await_final_response(
        self,
        predicate: Callable[[SipFrame], bool],
        timeout: float,
    ) -> SipFrame:
        """Await a final response without letting 1xx frames extend timeout."""
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise asyncio.TimeoutError("dialer SIP final response timeout")
            frame = await self._await_response(predicate, remaining)
            if not 100 <= (frame.status_code or 0) < 200:
                return frame

    async def _send_request(
        self, method: str, uri: str, headers: list[str], body: str = ""
    ) -> None:
        writer = self._writer
        assert writer is not None
        body_bytes = body.encode("utf-8")
        cseq = _header_from_lines(headers, "CSeq")
        call_id = _header_from_lines(headers, "Call-ID")
        if method == "MESSAGE":
            _LOGGER.info(
                "[abb] dialer: outbound SIP MESSAGE target=%s call_id=%s "
                "cseq=%s body=%r",
                uri, call_id, cseq, body,
            )
        elif method in ("INVITE", "ACK", "BYE"):
            _LOGGER.info(
                "[abb] dialer: outbound SIP %s target=%s call_id=%s cseq=%s "
                "content_length=%d",
                method, uri, call_id, cseq, len(body_bytes),
            )
        else:
            _LOGGER.debug(
                "[abb] dialer: outbound SIP %s target=%s call_id=%s cseq=%s "
                "content_length=%d",
                method, uri, call_id, cseq, len(body_bytes),
            )
        lines = [
            f"{method} {uri} SIP/2.0",
            *headers,
            f"Content-Length: {len(body_bytes)}",
            "",
            body,
        ]
        try:
            async with self._write_lock:
                writer.write("\r\n".join(lines).encode("utf-8"))
                await asyncio.wait_for(
                    writer.drain(),
                    timeout=SIP_WRITE_TIMEOUT,
                )
        except (ConnectionError, asyncio.TimeoutError) as err:
            await self._reset_connection_locked()
            if isinstance(err, asyncio.TimeoutError):
                raise ConnectionError("SIP request write timed out") from err
            raise

    async def _send_response(self, frame: SipFrame, code: int, reason: str) -> None:
        assert self._writer is not None
        lines = [f"SIP/2.0 {code} {reason}"]
        for via in frame.all_headers("Via"):
            lines.append(f"Via: {via}")
        for name in ("From", "To", "Call-ID", "CSeq"):
            v = frame.header(name)
            lines.append(f"{name}: {v}")
        lines.append(f"User-Agent: {USER_AGENT}")
        lines.append("Content-Length: 0")
        lines.append("")
        lines.append("")
        async with self._write_lock:
            self._writer.write("\r\n".join(lines).encode("utf-8"))
            await asyncio.wait_for(
                self._writer.drain(),
                timeout=SIP_WRITE_TIMEOUT,
            )

    async def _register(self, expires: int) -> None:
        tparam = ";transport=tls"
        reg_uri = f"sip:{self.domain}{tparam}"
        from_tag = uuid.uuid4().hex[:8]
        call_id = uuid.uuid4().hex[:16] + "@" + self.domain
        contact = (
            f"<sip:{self.username}@{self._local_ip}:{self._local_port};transport=tls>"
        )
        branch = "z9hG4bK-" + uuid.uuid4().hex[:12]

        cseq = self._cseq
        headers = [
            f"Via: SIP/2.0/TLS {self._local_ip}:{self._local_port};branch={branch};rport",
            "Max-Forwards: 70",
            f"From: <sip:{self.username}@{self.domain}{tparam}>;tag={from_tag}",
            f"To: <sip:{self.username}@{self.domain}{tparam}>",
            f"Call-ID: {call_id}",
            f"CSeq: {cseq} REGISTER",
            f"Contact: {contact}",
            f"Expires: {expires}",
            f"User-Agent: {USER_AGENT}",
        ]
        await self._send_request("REGISTER", reg_uri, headers)
        frame = await self._await_final_response(
            lambda f: _response_matches(
                f,
                call_id=call_id,
                cseq=cseq,
                method="REGISTER",
            ),
            timeout=10.0,
        )
        if frame.status_code in (401, 407):
            # 407/Proxy-Authenticate (Flexisip on the M22401-W) or
            # 401/WWW-Authenticate (mrange gateway) — same digest, different
            # header pair.  Mirrors the non-REGISTER path below.
            challenge_hdr = (
                "Proxy-Authenticate" if frame.status_code == 407 else "WWW-Authenticate"
            )
            auth_hdr = (
                "Proxy-Authorization" if frame.status_code == 407 else "Authorization"
            )
            challenge = _parse_challenge(frame.header(challenge_hdr))
            self._cseq += 1
            cseq = self._cseq
            auth = _digest(self.username, self.password, "REGISTER", reg_uri, challenge)
            new_branch = "z9hG4bK-" + uuid.uuid4().hex[:12]
            headers[0] = f"Via: SIP/2.0/TLS {self._local_ip}:{self._local_port};branch={new_branch};rport"
            headers[5] = f"CSeq: {cseq} REGISTER"
            headers.append(f"{auth_hdr}: {auth}")
            await self._send_request("REGISTER", reg_uri, headers)
            frame = await self._await_final_response(
                lambda f: _response_matches(
                    f,
                    call_id=call_id,
                    cseq=cseq,
                    method="REGISTER",
                ),
                timeout=10.0,
            )
        if frame.status_code != 200:
            raise RuntimeError(f"REGISTER failed: {frame.start_line}")
        self._cseq += 1

    async def dial(self, door: Door, *, audio_port: int, video_port: int) -> CallState:
        async with self._dialog_action_lock:
            return await self._dial_serialized(
                door,
                audio_port=audio_port,
                video_port=video_port,
                retry_on_connection_loss=True,
            )

    async def _dial_serialized(
        self,
        door: Door,
        *,
        audio_port: int,
        video_port: int,
        retry_on_connection_loss: bool = True,
    ) -> CallState:
        """Dial while the caller owns ``_dialog_action_lock``."""
        attempts = 2 if retry_on_connection_loss else 1
        for attempt in range(attempts):
            call_operation_started = False
            try:
                await self.ensure_connected()
                async with self._lock:
                    call_operation_started = True
                    # The intercom is exclusive — we can't have two simultaneous
                    # calls to the gateway.  If a previous call is still active
                    # (e.g. another camera entity hasn't finished its grace-
                    # period teardown), bump it before opening the new one.  The
                    # old session's ``close()`` will see a stale call_id and
                    # become a no-op for the SIP layer.
                    if self._call is not None:
                        _LOGGER.info(
                            "[abb] dialer: replacing active call %s with new dial to %s",
                            self._call.call_id, door.name,
                        )
                        try:
                            await self._hangup_locked()
                        except ConnectionError:
                            raise
                        except Exception as err:  # noqa: BLE001
                            _LOGGER.debug("[abb] dialer replace-hangup failed: %s", err)
                    return await self._dial_locked(door, audio_port, video_port)
            except asyncio.CancelledError:
                if call_operation_started:
                    async def _cleanup_cancelled_dial() -> None:
                        async with self._lock:
                            await self._reset_connection_locked()

                    cleanup = asyncio.create_task(
                        _cleanup_cancelled_dial(),
                        name="abb_cancelled_dial_cleanup",
                    )
                    try:
                        await asyncio.shield(cleanup)
                    except asyncio.CancelledError:
                        await cleanup
                raise
            except ConnectionError as err:
                async with self._lock:
                    await self._reset_connection_locked()
                if retry_on_connection_loss and attempt == 0:
                    _LOGGER.info(
                        "[abb] dialer: SIP connection lost while dialing %s; reconnecting once (%s)",
                        door.name, err,
                    )
                    continue
                raise
        raise RuntimeError("unreachable dial retry state")

    async def _send_non_2xx_invite_ack(
        self,
        frame: SipFrame,
        *,
        request_uri: str,
        branch: str,
        call_id: str,
        cseq: int,
        from_header: str,
        local_tag: str,
        fallback_to_header: str,
        local_contact: str,
    ) -> None:
        """Complete a failed INVITE transaction before retrying or returning."""
        to_header = frame.header("To") or fallback_to_header
        headers = [
            (
                f"Via: SIP/2.0/TLS {self._local_ip}:{self._local_port};"
                f"branch={branch};rport"
            ),
            "Max-Forwards: 70",
            f"From: {from_header};tag={local_tag}",
            f"To: {to_header}",
            f"Call-ID: {call_id}",
            f"CSeq: {cseq} ACK",
            f"Contact: {local_contact}",
            f"User-Agent: {USER_AGENT}",
        ]
        await self._send_request("ACK", request_uri, headers)

    async def _dial_locked(
        self, door: Door, audio_port: int, video_port: int
    ) -> CallState:
        base_addr = door.address
        request_uri = (
            base_addr if ";user=phone" in base_addr else base_addr + ";user=phone"
        )
        local_tag = uuid.uuid4().hex[:8]
        call_id = uuid.uuid4().hex[:16] + "@" + self.domain
        invite_branch = "z9hG4bK-" + uuid.uuid4().hex[:12]
        from_header = f"<sip:{self.username}@{self.domain};transport=tls>"
        to_header = f"<{request_uri}>"
        local_contact = f"<sip:{self.username}@{self._local_ip}:{self._local_port};transport=tls>"
        self._pending_camera_count_target = CallTarget(
            door=door, call_id=call_id, created_at=time.monotonic()
        )

        sdp = _build_offer_sdp(self.media_ip, audio_port, video_port, self.username)
        invite_cseq = self._cseq
        headers = [
            f"Via: SIP/2.0/TLS {self._local_ip}:{self._local_port};branch={invite_branch};rport",
            "Max-Forwards: 70",
            f"From: {from_header};tag={local_tag}",
            f"To: {to_header}",
            f"Call-ID: {call_id}",
            f"CSeq: {invite_cseq} INVITE",
            f"Contact: {local_contact}",
            f"User-Agent: {USER_AGENT}",
            "Allow: INVITE, ACK, CANCEL, OPTIONS, MESSAGE, INFO, REFER, BYE, NOTIFY, PRACK, UPDATE, SUBSCRIBE",
            "Supported: replaces, outbound",
            "Content-Type: application/sdp",
        ]
        await self._send_request("INVITE", request_uri, headers, sdp)

        frame = await self._await_final_response(
            lambda f: _response_matches(
                f,
                call_id=call_id,
                cseq=invite_cseq,
                method="INVITE",
            ),
            timeout=15.0,
        )

        if frame.status_code in (401, 407):
            await self._send_non_2xx_invite_ack(
                frame,
                request_uri=request_uri,
                branch=invite_branch,
                call_id=call_id,
                cseq=invite_cseq,
                from_header=from_header,
                local_tag=local_tag,
                fallback_to_header=to_header,
                local_contact=local_contact,
            )
            self._cseq += 1
            invite_cseq = self._cseq
            challenge_hdr = "Proxy-Authenticate" if frame.status_code == 407 else "WWW-Authenticate"
            auth_hdr = "Proxy-Authorization" if frame.status_code == 407 else "Authorization"
            challenge = _parse_challenge(frame.header(challenge_hdr))
            if not challenge.get("realm") or not challenge.get("nonce"):
                self._pending_camera_count_target = None
                raise RuntimeError(
                    f"INVITE auth challenge missing: {frame.start_line}"
                )
            auth = _digest(self.username, self.password, "INVITE", request_uri, challenge)
            new_branch = "z9hG4bK-" + uuid.uuid4().hex[:12]
            headers = [h for h in headers if not h.startswith("Authorization:") and not h.startswith("Proxy-Authorization:")]
            headers[0] = f"Via: SIP/2.0/TLS {self._local_ip}:{self._local_port};branch={new_branch};rport"
            headers[5] = f"CSeq: {invite_cseq} INVITE"
            headers.append(f"{auth_hdr}: {auth}")
            invite_branch = new_branch
            await self._send_request("INVITE", request_uri, headers, sdp)
            frame = await self._await_final_response(
                lambda f: _response_matches(
                    f,
                    call_id=call_id,
                    cseq=invite_cseq,
                    method="INVITE",
                ),
                timeout=15.0,
            )

        if frame.status_code != 200:
            await self._send_non_2xx_invite_ack(
                frame,
                request_uri=request_uri,
                branch=invite_branch,
                call_id=call_id,
                cseq=invite_cseq,
                from_header=from_header,
                local_tag=local_tag,
                fallback_to_header=to_header,
                local_contact=local_contact,
            )
            self._pending_camera_count_target = None
            raise RuntimeError(f"INVITE rejected: {frame.start_line}")

        remote_to = frame.header("To")
        m = re.search(r"tag=([^;>]+)", remote_to)
        remote_tag = m.group(1) if m else ""
        remote_contact_raw = frame.header("Contact")
        remote_contact = _name_addr_uri(remote_contact_raw)
        route_set = _uac_route_set(frame)
        ack_target, ack_route_headers = _dialog_target_and_routes(
            remote_contact or request_uri,
            route_set,
        )

        ack_branch = "z9hG4bK-" + uuid.uuid4().hex[:12]
        ack_headers = [
            f"Via: SIP/2.0/TLS {self._local_ip}:{self._local_port};branch={ack_branch};rport",
            "Max-Forwards: 70",
            *ack_route_headers,
            f"From: {from_header};tag={local_tag}",
            f"To: {remote_to or to_header}",
            f"Call-ID: {call_id}",
            f"CSeq: {invite_cseq} ACK",
            f"Contact: {local_contact}",
            f"User-Agent: {USER_AGENT}",
        ]
        try:
            # ACK for a 2xx INVITE response is a separate in-dialog request
            # and must be sent to the remote Contact. The gateway starts video
            # even when ACK is routed via the original URI, but it only opens
            # the audio leg after the Contact-targeted ACK.
            await self._send_request(
                "ACK",
                ack_target,
                ack_headers,
            )
            if not remote_tag or not _valid_dialog_contact(remote_contact):
                raise RuntimeError(
                    "INVITE 200 response lacks a valid dialog tag or Contact"
                )
            answer = parse_sdp(frame.body)
            self._call = CallState(
                door=door,
                call_id=call_id,
                local_tag=local_tag,
                remote_tag=remote_tag,
                invite_cseq=invite_cseq,
                request_uri=request_uri,
                remote_contact=remote_contact,
                audio_local_port=audio_port,
                video_local_port=video_port,
                answer=answer,
                route_set=route_set,
            )
            self._pending_camera_count_target = None
            self._cseq = max(self._cseq, invite_cseq) + 1
            return self._call
        except asyncio.CancelledError:
            self._pending_camera_count_target = None
            self._cseq = max(self._cseq, invite_cseq) + 1
            await self._shield_cleanup(
                self._best_effort_bye(
                    request_uri,
                    remote_contact,
                    call_id,
                    local_tag,
                    remote_tag,
                    from_header,
                    local_contact,
                    route_set,
                ),
                name="abb_cancelled_post_invite_cleanup",
            )
            raise
        except Exception as err:
            self._pending_camera_count_target = None
            _LOGGER.error("post-2xx setup failed (%s); sending best-effort BYE", err)
            self._cseq = max(self._cseq, invite_cseq) + 1
            await self._shield_cleanup(
                self._best_effort_bye(
                    request_uri,
                    remote_contact,
                    call_id,
                    local_tag,
                    remote_tag,
                    from_header,
                    local_contact,
                    route_set,
                ),
                name="abb_failed_post_invite_cleanup",
            )
            await self._reset_connection_locked()
            raise

    async def _best_effort_bye(
        self, request_uri: str, remote_contact: str, call_id: str,
        local_tag: str, remote_tag: str, from_header: str, local_contact: str,
        route_set: tuple[str, ...],
    ) -> None:
        if self._writer is None:
            return
        bye_branch = "z9hG4bK-" + uuid.uuid4().hex[:12]
        target, route_headers = _dialog_target_and_routes(
            remote_contact or request_uri,
            route_set,
        )
        to_value = (
            f"<{request_uri}>;tag={remote_tag}" if remote_tag else f"<{request_uri}>"
        )
        bye_cseq = self._cseq
        headers = [
            f"Via: SIP/2.0/TLS {self._local_ip}:{self._local_port};branch={bye_branch};rport",
            "Max-Forwards: 70",
            *route_headers,
            f"From: {from_header};tag={local_tag}",
            f"To: {to_value}",
            f"Call-ID: {call_id}",
            f"CSeq: {bye_cseq} BYE",
            f"Contact: {local_contact}",
            f"User-Agent: {USER_AGENT}",
        ]
        self._cseq += 1
        try:
            await self._send_request("BYE", target, headers)
            await asyncio.wait_for(
                self._await_final_response(
                    lambda f: _response_matches(
                        f,
                        call_id=call_id,
                        cseq=bye_cseq,
                        method="BYE",
                    ),
                    timeout=3.0,
                ),
                timeout=3.0,
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("best-effort BYE failed: %s", err)

    async def hangup(self, *, call_id: str | None = None) -> None:
        """Hang up the active call.

        ``call_id`` lets a caller scope the hangup to a specific call
        — useful when the dialer has been "replaced" by a newer dial:
        the previous session can pass its known call_id, and we'll
        skip the BYE if the active call is somebody else's.
        """
        async with self._dialog_action_lock:
            await self._hangup_serialized(call_id=call_id)

    async def _hangup_serialized(self, *, call_id: str | None = None) -> None:
        """Hang up while the caller owns ``_dialog_action_lock``."""
        async with self._lock:
            if (
                call_id is not None
                and self._call is not None
                and self._call.call_id != call_id
            ):
                _LOGGER.debug(
                    "[abb] dialer: hangup(call_id=%s) skipped — active call is %s",
                    call_id, self._call.call_id,
                )
                return
            await self._hangup_locked()

    async def _hangup_locked(self) -> None:
        if self._call is None or self._writer is None:
            return
        call = self._call
        bye_branch = "z9hG4bK-" + uuid.uuid4().hex[:12]
        target, route_headers = _dialog_target_and_routes(
            call.remote_contact or call.request_uri,
            call.route_set,
        )
        to_value = (
            f"<{call.request_uri}>;tag={call.remote_tag}"
            if call.remote_tag
            else f"<{call.request_uri}>"
        )
        bye_cseq = self._cseq
        headers = [
            f"Via: SIP/2.0/TLS {self._local_ip}:{self._local_port};branch={bye_branch};rport",
            "Max-Forwards: 70",
            f"From: <sip:{self.username}@{self.domain};transport=tls>;tag={call.local_tag}",
            f"To: {to_value}",
            f"Call-ID: {call.call_id}",
            f"CSeq: {bye_cseq} BYE",
            f"Contact: <sip:{self.username}@{self._local_ip}:{self._local_port};transport=tls>",
            *route_headers,
            f"User-Agent: {USER_AGENT}",
        ]
        await self._send_request("BYE", target, headers)
        self._cseq += 1
        try:
            await self._await_final_response(
                lambda f: _response_matches(
                    f,
                    call_id=call.call_id,
                    cseq=bye_cseq,
                    method="BYE",
                ),
                timeout=5.0,
            )
        except asyncio.TimeoutError:
            pass
        self._finish_call(call.call_id, "local_bye")

    async def send_active_message(
        self,
        body: str,
        *,
        timeout: float = 5.0,
        call_id: str | None = None,
    ) -> SipFrame | None:
        """Send a SIP MESSAGE inside the active surveillance dialog."""
        async with self._dialog_action_lock:
            return await self._send_active_message_serialized(
                body,
                timeout=timeout,
                call_id=call_id,
            )

    async def _send_active_message_serialized(
        self,
        body: str,
        *,
        timeout: float,
        call_id: str | None,
    ) -> SipFrame | None:
        """Send MESSAGE while the caller owns ``_dialog_action_lock``."""
        async with self._lock:
            if self._call is None:
                _LOGGER.warning(
                    "[abb] dialer: cannot send SIP MESSAGE body=%r, no active call",
                    body,
                )
                raise RuntimeError("cannot send SIP MESSAGE without active call")
            if call_id is not None and self._call.call_id != call_id:
                raise RuntimeError(
                    "active SIP call changed before MESSAGE could be sent"
                )
            if self._writer is None or self._writer.is_closing():
                _LOGGER.warning(
                    "[abb] dialer: cannot send SIP MESSAGE body=%r, SIP writer closed",
                    body,
                )
                raise ConnectionError("SIP connection is closed")

            call = self._call
            target, route_headers = _dialog_target_and_routes(
                call.remote_contact or call.request_uri,
                call.route_set,
            )
            branch = "z9hG4bK-" + uuid.uuid4().hex[:12]
            cseq = self._cseq
            to_value = (
                f"<{call.request_uri}>;tag={call.remote_tag}"
                if call.remote_tag
                else f"<{call.request_uri}>"
            )
            headers = [
                f"Via: SIP/2.0/TLS {self._local_ip}:{self._local_port};branch={branch};rport",
                "Max-Forwards: 70",
                f"From: <sip:{self.username}@{self.domain};transport=tls>;tag={call.local_tag}",
                f"To: {to_value}",
                f"Call-ID: {call.call_id}",
                f"CSeq: {cseq} MESSAGE",
                f"Contact: <sip:{self.username}@{self._local_ip}:{self._local_port};transport=tls>",
                *route_headers,
                f"User-Agent: {USER_AGENT}",
                "Content-Type: text/plain",
            ]

            def _matches_message_response(expected_cseq: int):
                def _predicate(frame: SipFrame) -> bool:
                    return _response_matches(
                        frame,
                        call_id=call.call_id,
                        cseq=expected_cseq,
                        method="MESSAGE",
                    )

                return _predicate

            async def _wait_message_response(expected_cseq: int) -> SipFrame | None:
                try:
                    return await self._await_final_response(
                        _matches_message_response(expected_cseq), timeout=timeout
                    )
                except asyncio.TimeoutError:
                    _LOGGER.warning(
                        "[abb] dialer: no SIP MESSAGE response within %.1fs "
                        "call_id=%s cseq=%d body=%r",
                        timeout, call.call_id, expected_cseq, body,
                    )
                    return None

            await self._send_request("MESSAGE", target, headers, body)
            self._cseq += 1
            frame = await _wait_message_response(cseq)
            if frame is None:
                return None

            if frame.status_code in (401, 407):
                challenge_hdr = (
                    "Proxy-Authenticate"
                    if frame.status_code == 407
                    else "WWW-Authenticate"
                )
                auth_hdr = (
                    "Proxy-Authorization"
                    if frame.status_code == 407
                    else "Authorization"
                )
                challenge = _parse_challenge(frame.header(challenge_hdr))
                if not challenge:
                    raise RuntimeError(
                        f"MESSAGE auth challenge missing: {frame.start_line}"
                    )
                cseq = self._cseq
                new_branch = "z9hG4bK-" + uuid.uuid4().hex[:12]
                auth = _digest(
                    self.username, self.password, "MESSAGE", target, challenge
                )
                headers = [
                    h for h in headers
                    if not h.startswith("Authorization:")
                    and not h.startswith("Proxy-Authorization:")
                ]
                headers[0] = (
                    f"Via: SIP/2.0/TLS {self._local_ip}:{self._local_port};"
                    f"branch={new_branch};rport"
                )
                headers[5] = f"CSeq: {cseq} MESSAGE"
                headers.append(f"{auth_hdr}: {auth}")
                _LOGGER.info(
                    "[abb] dialer: retrying SIP MESSAGE with %s after %s "
                    "call_id=%s cseq=%d body=%r",
                    auth_hdr, frame.start_line, call.call_id, cseq, body,
                )
                await self._send_request("MESSAGE", target, headers, body)
                self._cseq += 1
                frame = await _wait_message_response(cseq)
                if frame is None:
                    return None

            _LOGGER.info(
                "[abb] dialer: SIP MESSAGE response %s call_id=%s cseq=%s body=%r",
                frame.start_line,
                call.call_id,
                frame.header("CSeq"),
                body,
            )
            if frame.status_code is not None and frame.status_code >= 300:
                raise RuntimeError(f"MESSAGE rejected: {frame.start_line}")
            return frame

    @staticmethod
    def _same_door(left: Door, right: Door) -> bool:
        """Compare two dialog targets without relying on display names."""
        if left.station_id and right.station_id:
            return left.station_id == right.station_id
        return left.address == right.address

    async def _reset_uncertain_unlock_serialized(self) -> None:
        """Drop an uncertain outbound transaction before another action."""
        async with self._lock:
            await self._reset_connection_locked()

    @staticmethod
    async def _shield_cleanup(awaitable: Awaitable[None], *, name: str) -> None:
        """Finish SIP cleanup even when the caller is being cancelled."""
        cleanup = asyncio.create_task(awaitable, name=name)
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            await cleanup
            raise

    async def unlock_door(
        self,
        door: Door,
        body: str,
        *,
        timeout: float = 5.0,
    ) -> bool:
        """Operate one M22401 door without retrying an uncertain command."""
        body = str(body)
        if not body or len(body) > 64 or "\r" in body or "\n" in body:
            raise ValueError("invalid SIP MESSAGE body")

        async with self._dialog_action_lock:
            active = self.active_call
            if active is not None:
                if not self._same_door(active.door, door):
                    _LOGGER.warning(
                        "[abb] refusing unlock for %s while outbound call to %s "
                        "is active",
                        door.name,
                        active.door.name,
                    )
                    return False
                frame = await self._send_active_message_serialized(
                    body,
                    timeout=timeout,
                    call_id=active.call_id,
                )
                return frame is not None and 200 <= (frame.status_code or 0) < 300

            await self.ensure_connected()
            audio_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            video_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            call: CallState | None = None
            try:
                audio_sock.bind((self.media_ip, 0))
                video_sock.bind((self.media_ip, 0))
                call = await self._dial_serialized(
                    door,
                    audio_port=audio_sock.getsockname()[1],
                    video_port=video_sock.getsockname()[1],
                    retry_on_connection_loss=False,
                )
                frame = await self._send_active_message_serialized(
                    body,
                    timeout=timeout,
                    call_id=call.call_id,
                )
                return frame is not None and 200 <= (frame.status_code or 0) < 300
            except asyncio.CancelledError:
                if call is None:
                    await self._shield_cleanup(
                        self._reset_uncertain_unlock_serialized(),
                        name="abb_cancelled_unlock_reset",
                    )
                raise
            except Exception:
                if call is None:
                    await self._shield_cleanup(
                        self._reset_uncertain_unlock_serialized(),
                        name="abb_failed_unlock_reset",
                    )
                raise
            finally:
                if call is not None:
                    try:
                        await self._shield_cleanup(
                            self._hangup_serialized(call_id=call.call_id),
                            name="abb_unlock_dialog_cleanup",
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception as err:  # noqa: BLE001
                        _LOGGER.warning(
                            "[abb] unlock teardown failed for %s: %s",
                            door.name,
                            err,
                        )
                        try:
                            await self._shield_cleanup(
                                self._reset_uncertain_unlock_serialized(),
                                name="abb_unlock_teardown_reset",
                            )
                        except Exception as reset_err:  # noqa: BLE001
                            _LOGGER.debug(
                                "[abb] reset after unlock teardown failed for "
                                "%s: %s",
                                door.name,
                                reset_err,
                            )
                audio_sock.close()
                video_sock.close()

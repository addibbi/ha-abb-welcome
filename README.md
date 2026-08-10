# ABB Welcome - Home Assistant integration

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=rankjie&repository=ha-abb-welcome&category=integration)

Local controls, ring detection, and intercom media for supported ABB Welcome /
Busch-Jaeger IP gateways and Wi-Fi indoor stations.

This integration is LAN-first. Pairing uses the ABB MyBuildings cloud portal
once, then unlocks, realtime ring detection, and live video/audio run directly
against the gateway on your local network.

## Supported hardware

- **ABB Welcome IP Gateway 83341/83342** (system type `mrange`) — full support:
  realtime ring detection (local SIP), live video/audio streams, talkback, door
  unlock, cloud event history and ring screenshots. Pairing is fully automatic:
  the integration approves itself via the gateway's local web admin.
- **ABB Welcome M22401-W Wi-Fi Indoor Station** — pairing happens entirely in
  the Home Assistant UI: add the integration, choose *ABB Welcome M22401-W*,
  enter your MyBuildings credentials and the station's IP, pick your station
  from the discovered list, and finish the flow. On this station, pairing
  approval is implicit: the ACL is granted on the first portal poll without a
  confirmation in the app or on the panel.
  Feature rollout on this hardware is staged and each capability is enabled
  only after verification: cloud event history and doorbell screenshots
  (30-second cloud polling), realtime SIP ring detection, live H.264/PCMA media
  and explicit push-to-talk are supported. Door unlock uses a dedicated,
  fail-closed adapter: it prefers the matching accepted incoming call and,
  when no such dialog exists, uses a short `INVITE` -> `MESSAGE` -> `BYE`
  exchange. An uncertain result is never retried automatically.
  Notes users must know: starting a new enrollment registers one MyBuildings
  client — an abandoned setup leaves a client that can only be removed from the
  ABB Welcome app; the station exposes no admin CGI, so the door list comes from
  the pairing ACL and safely learns a missing outdoor station after a validated
  SIP dialog ends (the `refresh_doors` service is a no-op for this hardware);
  when Home Assistant runs in Docker, use host networking for realtime SIP,
  because the SIP Contact header advertises the container address otherwise.

The M22401 pairing, missing-door discovery, negotiated-payload filtering, SPS
gate, PLI/FIR keyframe requests, `panel_audio` diagnostic option and
accepted-dialog unlock path build on protocol observations from
[asiersan's fork][asiersan-fork] and the discussion in
[upstream issue #18][issue-18]. The implementation here keeps model behavior
behind gateway profiles, validates crypto, learned stations and unlock
responses fail-closed, and persists topology after the dialog without a forced
reload.

For Apple Home / HomeKit, use the companion
[ABB HA Doorbell Scrypted plugin][scrypted-bridge]. The Scrypted plugin imports
ABB Welcome stations into Apple Home as full HomeKit doorbells with live video,
doorbell notifications, and two-way audio.

> [!IMPORTANT]
> **Want ABB Welcome in Apple Home? Use Scrypted.**
>
> HA's native HomeKit bridge can expose a basic camera/ring sensor, but it does
> not provide the full HomeKit doorbell experience. For Apple Home notifications,
> live video, audio, talkback, and safer pickup handling, install this HA
> integration first, then add the companion
> [ABB HA Doorbell Scrypted plugin][scrypted-bridge].

## Features

- One Home Assistant **button entity per unlock-capable outdoor station**.
- **Camera entities** for discovered door stations, backed by HA's bundled
  go2rtc/WebRTC path.
- **LAN H.264 video + PCMA/G.711 audio** for live intercom streams.
- **Talkback services** for the active stream. The Scrypted plugin uses these to
  provide HomeKit microphone audio.
- **Streaming enabled switch** to explicitly arm live streaming. Turning it off
  tears down active streams and hangs up active calls.
- **Allow pickup switch** for incoming doorbell calls. When disabled, HA will not
  accept the ringing INVITE, leaving phones and indoor stations free to answer.
- **Realtime ring binary sensor** that listens for local SIP INVITE packets and
  fires quickly when someone presses the doorbell.
- `abb_welcome_ring` Home Assistant event with station id, station name, caller
  URI, call id, and timestamp.
- **Image entity** with the latest gateway screenshot from event history.
- **Event entity** and **last-event sensor** for ring / call / door-open history.
- **Refresh Events** button for a manual portal event poll.
- **Refresh outdoor stations** service for re-reading the gateway door list.
- Switchable unlock strategy for 83341/83342 gateways that need a different SIP
  unlock path; M22401-W uses its profile-specific dialog adapter.
- LAN RTSP proxy for Scrypted/HomeKit, with automatic free-port selection and
  discovery refresh events.

## Requirements

- A supported ABB Welcome device reachable on your local network: an **83341 /
  83342 IP Gateway** or an **M22401-W Wi-Fi Indoor Station**.
- An **ABB-Welcome / Busch-Jaeger MyBuildings** account already linked to that
  device.
- For an IP Gateway, the **web admin password** used at
  `https://<gateway-ip>/`. The M22401-W does not require or expose this field.
- For Apple Home: a working Scrypted installation and the
  [ABB HA Doorbell Scrypted plugin][scrypted-bridge].

## Installation

### HACS

Click the badge to add this repository to HACS:

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=rankjie&repository=ha-abb-welcome&category=integration)

Then install **ABB Welcome** from HACS and restart Home Assistant.

If the badge does not work, open HACS -> **Custom repositories**, add
`https://github.com/rankjie/ha-abb-welcome` as an *Integration*, and install it.

### Manual

Copy `custom_components/abb_welcome/` into Home Assistant's
`config/custom_components/` directory and restart Home Assistant.

## Home Assistant Setup

Open Settings -> **Devices & Services** -> **Add Integration** -> **ABB
Welcome**, then choose the matching hardware profile.

For an IP Gateway, fill in:

- MyBuildings portal **username**
- MyBuildings portal **password**
- Gateway local **IP address**
- Gateway **web admin password**

Optional: if automatic setup cannot read the gateway UUID from the local
`portalclient.cgi` endpoint, fill in **Gateway Portal UUID** from the gateway web
admin Portal page or ABB Welcome mobile app, then retry.

The integration then:

1. Generates a fresh RSA keypair and requests a client certificate from the
   MyBuildings portal.
2. Reads the gateway UUID from the local gateway admin API.
3. Computes the gateway integrity code from the certificate fingerprint.
4. Sends a `welcome.connect` event so the gateway sees a pending pairing entry.
5. Logs into the gateway admin API, finds that pending entry, sets permissions,
   and submits the integrity code.
6. Polls for the gateway ACL update, decrypts the SIP password, reads the door
   list, and creates HA entities.

A successful pairing typically completes in under 15 seconds.

For an M22401-W, provide the MyBuildings credentials and station IP. Home
Assistant verifies SIP TLS reachability before registering a cloud client, then
lets you select the station (or enter its Portal UUID manually), sends the
connect event, polls the implicit ACL and creates the realtime ring entities.

## Apple Home / HomeKit

> [!IMPORTANT]
> **Full Apple Home doorbell = HA integration + Scrypted plugin.**
>
> Do **not** rely on HA's native HomeKit bridge if you want a real Apple Home
> doorbell. HA can expose a one-way camera and ring sensor, but the usable
> HomeKit microphone path, Apple Home doorbell accessory, and pickup-safety
> controls are provided by the companion
> [ABB HA Doorbell Scrypted plugin][scrypted-bridge].

| Goal | Use |
|---|---|
| Door buttons, HA cameras, ring events, SIP/RTP media, talkback services | This Home Assistant integration |
| Import ABB stations into Apple Home as full HomeKit doorbells | [ABB HA Doorbell Scrypted plugin][scrypted-bridge] |
| HomeKit microphone / two-way audio | Scrypted plugin, backed by HA talkback services |
| Apple TV/Home Hub preview blocking | Scrypted plugin **HomeKit Pickup Safety** |
| Basic one-way HomeKit camera only | HA native HomeKit bridge, if you do not need talkback |

```mermaid
flowchart LR
    Door[ABB Welcome door station] -->|SIP INVITE ring| HA[Home Assistant integration]
    HA -->|ring event + camera entities + talkback services| Scrypted[Scrypted plugin]
    Scrypted -->|Doorbell accessory| HomeKit[Apple Home]
    HomeKit -->|live view + microphone| Scrypted
    Scrypted -->|PCM talkback services| HA
    HA -->|PCMA/G.711 RTP| Door

    TV[Apple TV / Home Hub preview] -. optional local preview .-> Scrypted
    Scrypted -. HomeKit Pickup Safety can block local preview .-> TV
```

Recommended setup:

1. Install and configure this HA integration.
2. Confirm the HA camera stream works by turning on
   `switch.<gateway>_streaming_enabled` and opening a camera.
3. Install the [Scrypted plugin][scrypted-bridge].
4. In the Scrypted plugin settings, enter:
   - **Home Assistant URL**
   - **Home Assistant Token** (a long-lived access token)
5. Leave **Primary Door Station** blank unless you want a specific station to
   keep the existing `front-door` HomeKit identity.
6. Add the Scrypted doorbells to Scrypted's HomeKit plugin.
7. Keep Scrypted HomeKit **Transcode Video** and **Transcode Audio** enabled.
   The plugin enables them automatically, but they should stay on for reliable
   Home app video and audio.

The Scrypted plugin discovers HA camera entities, station ids, ring state,
snapshot image data, the streaming switch, and each camera's `lan_rtsp_url`.
When HA reloads or moves the LAN RTSP proxy to another port, it fires
`abb_welcome_discovery_changed`; Scrypted listens for that event and refreshes
without subscribing to every HA entity.

### Doorbell Ring Flow

The intended Apple Home flow is:

1. Someone presses a door station.
2. HA receives the local SIP `INVITE`.
3. HA fires `abb_welcome_ring` and updates the ring binary sensor.
4. Scrypted turns that into a HomeKit doorbell notification.
5. If the user opens the Home notification or live view, Scrypted asks HA for the
   matching stream.
6. HA accepts the pending incoming call for that station, or proactively dials
   the station for manual live view.
7. HomeKit receives video/audio, and HomeKit microphone audio is sent back
   through HA talkback services.

Receiving the ring does **not** answer the intercom by itself. HA only arms the
stream. The call is accepted when a real stream consumer opens the camera.

### Allow Pickup

`switch.<gateway>_allow_pickup` controls whether HA/Scrypted/HomeKit may answer
an incoming ringing call.

- **On**: an incoming ring arms streaming for that station. Opening the matching
  camera from HomeKit can pick up the ringing call.
- **Off**: an incoming ring force-disarms streaming. HA still reports the ring,
  but it refuses HomeKit/Scrypted pickup so phones and indoor stations can
  answer safely.

This is independent from manual proactive streaming. You can still turn on
`Streaming enabled` and open a camera outside a ring.

### Apple TV / Home Hub Preview

Apple TV and some Home Hubs may open a local preview immediately after a
doorbell ring. ABB Welcome intercom media is exclusive, so an automatic preview
can occupy the call before a person answers.

If Apple Home uses an Apple TV or Home Hub:

- Configure **HomeKit Pickup Safety** in the Scrypted plugin.
- Assign the Apple TV/Home Hub a fixed LAN IP if possible.
- Enter that IP in Scrypted's **Apple TV / Home Hub IPs** setting if you want
  automatic local previews blocked.
- Leave the IP field blank if you do not want preview blocking.
- Do not enable Scrypted Rebroadcast or Prebuffer for ABB doorbells.

The Scrypted block only rejects matching **local** HomeKit preview requests
during the ring window. Manual Home app viewing and remote viewing through the
same Home Hub remain allowed.

## Entities

The integration creates one HA device for the gateway.

For each unlock-capable outdoor station:

- `button.<gateway>_<door_name>` - unlocks that station.
- `camera.<gateway>_<door_name>` - live intercom stream for that station.

Gateway-level entities:

- `switch.<gateway>_streaming_enabled` - arms stream startup for a short window.
  Turning it off tears down active streams/calls.
- `switch.<gateway>_allow_pickup` - allows or refuses incoming-call pickup.
- `binary_sensor.<gateway>_intercom_ringing` - turns on briefly when a SIP ring
  is observed.
- `image.<gateway>_latest_screenshot` - latest gateway screenshot from event
  history.
- `event.<gateway>_intercom` - ring / call / door-open event entity.
- `sensor.<gateway>_last_event` - latest non-screenshot portal event.
- `sensor.<gateway>_sip_listener` - diagnostic state for the realtime SIP
  listener.
- `button.<gateway>_refresh_events` - manually poll portal event history.

Unlock example:

```yaml
service: button.press
target:
  entity_id: button.abb_welcome_outdoor_1
```

## Streaming

ABB intercom media is exclusive, so live streams are gated.

Manual stream:

1. Turn on `switch.<gateway>_streaming_enabled`.
2. Open the desired `camera.<gateway>_<door_name>` within the armed window.
3. HA dials the selected station and passes H.264 video plus PCMA/G.711 audio to
   go2rtc/WebRTC and to Scrypted/HomeKit.

M22401-W negotiates a device-specific AES envelope for its RTP payloads. If an
SDP media leg advertises crypto, the integration accepts exactly one supported
suite with one 16-byte inline key, validates the envelope length and padding,
and decrypts it locally. Malformed or unsupported crypto aborts the media
session; it never falls back to plaintext. The WebRTC profile and parameter
sets are derived from the negotiated H.264 payload and in-band SPS/PPS.

Turning off `switch.<gateway>_streaming_enabled` immediately disarms streaming
and closes active stream sessions.

The switch exposes useful attributes:

- `reason`: why streaming is armed (`manual`, `ring`, etc.).
- `target_station_id`: station id allowed during a ring-scoped arm.
- `remaining_seconds`: time left in the arm window.

You can also arm streaming from an automation:

```yaml
service: abb_welcome.arm_streaming
data:
  station_id: "100000001"
  duration: 60
```

## Talkback

HA exposes talkback as services for the currently active stream. These services
are mainly intended for the Scrypted plugin.

- `abb_welcome.talk_start`
- `abb_welcome.talk_stop`
- `abb_welcome.talk_pcm16le`
- `abb_welcome.talk_tone`

The audio format for `talk_pcm16le` is base64-encoded 8 kHz mono signed 16-bit
little-endian PCM. HA converts it to continuous PCMA/G.711 A-law RTP on the
active call's audio leg. Idle talkback sends no RTP audio; `talk_start` alone
also remains silent until the first complete PCM frame arrives. Voice frames
then continue in the same RTP sequence until `talk_stop`.

Scrypted assigns a per-client `talkback_session_id` so stale clients cannot stop
or overwrite a newer microphone session.

## ABB Welcome Intercom Card

The integration ships a Lovelace card for the complete intercom flow. The
module is registered automatically when the first ABB Welcome config entry
loads; no HACS frontend resource is normally required. Home Assistant versions
with dynamic frontend removal also unregister it when the last entry unloads;
older supported cores keep the inert module route until restart.

Minimal configuration:

```yaml
type: custom:abb-welcome-intercom-card
camera: camera.front_door
```

The card discovers the matching ring sensor and unlock button from Home
Assistant's standard entity/device registries. They can also be selected
explicitly:

```yaml
type: custom:abb-welcome-intercom-card
camera: camera.front_door
ring_sensor: binary_sensor.intercom_ringing
unlock_button: button.front_door
name: Front door
```

Behavior and safety invariants:

- At rest the card renders a neutral placeholder: it does not start WebRTC,
  arm streaming, request the microphone, or show a potentially stale snapshot.
- **Live** resolves the camera's config entry and station id, then arms only
  that exact target. Missing or ambiguous ownership fails closed. Stop and
  lifecycle cleanup release only that card's owner token, so a stale release
  cannot disarm a ring or a newer card session.
- Street audio starts muted and can be enabled explicitly with the speaker
  control. **Hold to talk** owns one `talkback_session_id`, buffers the first
  words while `talk_start` completes, and always stops on release, disconnect,
  focus loss, page hide, config change, or card removal. The browser microphone
  track is released immediately after every hold; a backend first-frame and
  inactivity watchdog also expires abandoned talkback ownership.
- **Unlock** requires an inline two-step confirmation and presses the standard
  Home Assistant button exactly once. A timeout or uncertain result is never
  retried by the card.
- Ring indication is filtered by the selected station, so multiple door cards
  under one gateway do not all present the same ring.

The frontend contains no gateway-model branches: MRANGE and M22401-W use the
same camera, ring, button, and public `abb_welcome.talk_*` contracts. MRANGE
compatibility is covered by offline contract tests; this work did not perform a
new MRANGE hardware stream, microphone, or unlock action.

## Scrypted RTSP Endpoint

Scrypted needs a LAN-reachable RTSP URL. HA's bundled go2rtc RTSP listener is
localhost-only, so this integration exposes it through a small LAN TCP proxy.

Port selection starts at:

```text
rtsp://<home-assistant-lan-ip>:18556/<go2rtc_stream>
```

Each camera exposes:

- `go2rtc_stream`: the stream name, such as `abb_100000001`.
- `lan_rtsp_url`: the complete URL Scrypted should use.
- `lan_rtsp_proxy_port`: the selected proxy port.
- `lan_rtsp_proxy_running`: whether the proxy is running.

On setup/reload, the integration tries the saved preferred port first. If that
port is occupied, it scans upward from `18556`, starts on the first free port,
and persists the new port in the config entry options. This avoids requiring a
hard-coded reserved port.

After camera entities load, HA fires `abb_welcome_discovery_changed` with the
current proxy host, port, running state, and change reason. The Scrypted plugin
uses that event to refresh its station list and RTSP URLs.

## ONVIF RTSP Backchannel

The LAN RTSP endpoint also exposes an optional PCMA/G.711 A-law backchannel
following the [ONVIF Streaming 22.06 specification][onvif-streaming]. A client
negotiates it with `Require: www.onvif.org/ver20/backchannel` on `DESCRIBE`.
Unsupported `Require` tags fail closed with RTSP `551`; a backchannel track
cannot be set up on a connection that did not complete that negotiation.

Current [go2rtc RTSP client behavior][go2rtc-rtsp-client] sends the ONVIF
`Require` tag on `DESCRIBE` but does not repeat it on later requests. The server
therefore remembers a successful negotiation for that connection and accepts
the omission on its matching `SETUP`, `PLAY`, and `TEARDOWN`. If a go2rtc source
has fragment options that override its defaults, request the backchannel
explicitly:

```yaml
streams:
  abb_front_door: rtsp://home-assistant.local:18556/abb_100000001#backchannel=1
```

Protocol checklist:

| Step | Contract |
|---|---|
| `DESCRIBE` | Requires the exact ONVIF tag and advertises normal server-to-client tracks as `a=recvonly`, plus one PCMA/8000 client-to-server track as `a=sendonly`. |
| `SETUP` | Accepts only the advertised backchannel control URI and validated, non-overlapping TCP interleaved channels after negotiation. |
| `PLAY` | Returns `200` before accepting media; `PLAY` itself sends no audio to the ABB device. |
| RTP | The first valid PCMA packet acquires the same single-owner talkback adapter used by `abb_welcome.talk_*`; wrong channels, payload types, malformed RTP, and stale owners are rejected. |
| `TEARDOWN` / disconnect | Stops talkback and releases ownership idempotently; an inactivity watchdog performs the same cleanup for an abandoned client. |

This keeps the media leg silent while idle: negotiation, `SETUP`, and `PLAY`
never generate panel-bound RTP. The endpoint is intended for a trusted LAN and
does not add Internet-facing authentication; do not expose it through a router
or public reverse proxy. Its narrow codec, channel and ownership checks reduce
accidental or stale audio injection, but do not turn an untrusted LAN into a
safe boundary.

The backchannel design also credits the prior protocol observations discussed
in [upstream issue #18][issue-18]. Once this PR is installed,
[Advanced Camera Card v8][advanced-camera-card-v8] can be evaluated as an
optional ONVIF/go2rtc frontend. It is not a drop-in replacement for the bundled
ABB card: it does not call `abb_welcome.talk_*` or manage the ABB SIP call,
stream-arm, and unlock lifecycle. No physical microphone, panel, or lock action
was used to claim this protocol support. The RTSP negotiation was smoke-tested
offline over loopback with go2rtc v1.9.14; device-side talkback remains a
separate hardware verification gate.

## Services

- `abb_welcome.refresh_doors` - re-read outdoor stations from the gateway admin
  CGI and reload the entry if the list changed.
- `abb_welcome.arm_streaming` - arm streaming for all stations or one
  `station_id`.
- `abb_welcome.talk_start` - start sending queued microphone audio on the active
  stream.
- `abb_welcome.talk_stop` - stop voice audio and suspend the talkback RTP leg.
- `abb_welcome.talk_pcm16le` - queue base64 PCM16LE microphone audio.
- `abb_welcome.talk_tone` - send a short generated tone for testing.
- `abb_welcome.export_credentials` - export stored SIP/gateway credentials to a
  JSON file for local debugging. This output contains secrets.

## Realtime Ring Event

Every incoming SIP ring fires `abb_welcome_ring` on the Home Assistant event bus.

Example payload:

```json
{
  "caller_uri": "sip:100000001@ipgw6cce7a2bb673;user=phone",
  "caller_user": "100000001",
  "station_id": "100000001",
  "station": "Outdoor 1",
  "station_name": "Outdoor 1",
  "call_id": "1293890397@192.168.178.112",
  "received_at": 1777723346.1623127
}
```

Automation example:

```yaml
condition:
  - condition: template
    value_template: "{{ trigger.event.data.station_id == '100000001' }}"
```

## Options

Open the integration's **Configure** menu to change behavior after setup.

Options:

- **Unlock strategy (83341/83342 only)**
- **Advertised Home Assistant LAN host**: blank means auto-detect.
- **Preferred LAN RTSP proxy port**: tried first; HA falls back to another free
  port if it is occupied.
- **Allow pickup from streams**: default for the `Allow pickup` switch.
- **Publish door station audio on the local stream**: diagnostic M22401-W kill
  switch for inbound panel audio. It does not change SIP negotiation, AES,
  talkback availability or packet cadence.

### Unlock Strategy

These strategies apply to 83341/83342-compatible `mrange` gateways. The
M22401-W does not use this option; its gateway profile selects the dialog flow
described below.

| Strategy | What it does | When to use |
|---|---|---|
| **Hybrid** *(default)* | Plain SIP `MESSAGE` for the first outdoor station, `INVITE`-then-`MESSAGE` for the rest. | Best of both worlds on most setups. |
| **Fast** | Plain SIP `MESSAGE` for every door. | Lowest latency. Some gateways do not accept a `MESSAGE` without an active call session. |
| **Standard** | `INVITE` to bring the call up, then `MESSAGE`, then `BYE`. | Most compatible. Adds roughly 1-2 seconds per unlock. |

If a door does not open with Hybrid, switch to **Standard** first. If every door
works with **Fast**, you can leave it there for the lowest-latency setup.

### M22401-W Unlock

The M22401-W unlock button uses the common gateway runtime and follows one
profile-specific flow:

- When the selected outdoor station has a matching accepted incoming call, the
  integration sends the authenticated unlock `MESSAGE` inside that dialog.
- A matching outbound camera dialog may be reused without interrupting its
  stream; a dialog for another station is refused.
- When no matching dialog exists, the integration starts a short outbound
  `INVITE`, sends the unlock `MESSAGE` after the call is established, and
  always attempts to finish with `BYE`.

Responses are correlated with the dialog's Call-ID, CSeq and method. A timeout,
disconnect or other uncertain result is reported as a failure and is never
followed by another unlock attempt, because the first command may already have
operated the lock. Dialog and transport cleanup is performed on every exit
path.

## Troubleshooting

- **Cannot reach the gateway web admin on HTTPS port 443**: check the gateway IP
  and that Home Assistant can route to it.
- **Invalid portal credentials**: the MyBuildings portal rejected the username or
  password.
- **Gateway admin password is wrong**: log into `https://<gateway-ip>/` manually
  as `admin` to confirm the password.
- **Could not read the gateway's portal UUID**: fill in **Gateway Portal UUID**
  manually and retry.
- **The gateway did not see our pairing request**: retry pairing; the
  portal-to-gateway link may have been briefly delayed.
- **A door does not open on an 83341/83342 gateway**: try **Standard** unlock
  strategy.
- **An M22401-W door does not open**: retry only after independently confirming
  that the first command did not operate the lock. The 83341/83342 unlock
  strategy option does not change the M22401-W dialog flow.
- **WebRTC says `wrong response on DESCRIBE`**: turn on `Streaming enabled` and
  open the camera within the armed window.
- **Camera has video but no audio**: confirm you are on a current version and
  that the stream includes the PCMA/G.711 audio track.
- **HomeKit has video but no microphone**: add the doorbells through the
  [Scrypted plugin][scrypted-bridge], not only through HA's native HomeKit
  bridge.
- **Apple TV opens a preview by itself**: configure Scrypted **HomeKit Pickup
  Safety**, enter the Apple TV/Home Hub fixed LAN IP, and keep
  Rebroadcast/Prebuffer disabled for ABB doorbells.
- **Scrypted cannot load stream after HA reload**: click **Refresh Discovery** in
  the Scrypted plugin, or check the camera `lan_rtsp_url` attribute.

## Tested Hardware

- **ABB 83342 IP Gateway**, firmware `ASM04_GW_V6.25_20250513_MP_TIDM365`,
  system type `mrange`, 3 outdoor stations.
- **ABB M22401-W Wi-Fi Indoor Station**, system type
  `m22401_wifi_station`, one outdoor station: UI pairing, implicit ACL grant,
  persistent SIP registration and realtime ring were verified on hardware.
  Media, talkback and the fail-closed unlock adapter are covered by the offline
  protocol and regression suite. This refactoring performed no new stream,
  microphone or unlock action on the panel or physical lock.

Reports for other models and firmware versions are welcome.

## License

MIT - see [LICENSE](LICENSE).

[scrypted-bridge]: https://github.com/rankjie/abb-ha-doorbell
[asiersan-fork]: https://github.com/asiersan/ha-abb-welcome
[issue-18]: https://github.com/rankjie/ha-abb-welcome/issues/18
[onvif-streaming]: https://www.onvif.org/specs/2206/ONVIF-Streaming-Spec-v2206.pdf
[go2rtc-rtsp-client]: https://github.com/AlexxIT/go2rtc/blob/c245815e75e2a5fd60b4290f12bfc04e55a984d3/pkg/rtsp/client.go
[advanced-camera-card-v8]: https://github.com/dermotduffy/advanced-camera-card/releases/tag/v8.0.0-rc.3

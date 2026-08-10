/*
 * abb-welcome-intercom-card.js — ABB Welcome intercom Lovelace card.
 *
 * A dashboard card for ABB Welcome / Busch-Jaeger door stations: camera live
 * view (video + street audio), press-and-hold browser-microphone talkback via
 * the abb_welcome.talk_start / talk_pcm16le / talk_stop services, and door
 * unlock through the integration's existing button entity with an explicit
 * two-step confirmation.
 *
 * Safety invariants (mirrored by tests under tests/frontend/):
 * - The idle card performs zero service calls and never mounts a player;
 *   opening the stream is always a direct user gesture ("Live").
 * - Microphone capture only ever starts inside a press gesture, and the
 *   "talking" state is shown only after the first PCM chunk was accepted —
 *   talk_start alone must never look like working talkback.
 * - Unlock always requires the inline confirmation step and is never retried
 *   automatically: an uncertain in-dialog outcome may already have operated
 *   the lock.
 * - Every release/cancel/focus-loss/visibility/disconnect path funnels into
 *   one idempotent stop that sends talk_stop and stops capture immediately.
 *
 * Module layout: the pure logic below is exported and imported directly by
 * `node --test` (no DOM at module scope); the custom element at the bottom is
 * defined only in a browser context. This file and pcm-worklet.js are the
 * only two served assets — the worklet URL derives its ?v= cache-buster from
 * this module's own import.meta.url.
 */

// ---------------------------------------------------------------------------
// Constants
// ---------------------------------------------------------------------------

export const CARD_TAG = "abb-welcome-intercom-card";

export const CARD_VERSION = (() => {
  try {
    return new URL(import.meta.url).searchParams.get("v") || "dev";
  } catch (_err) {
    return "dev";
  }
})();

// 1024 samples = 128 ms at 8 kHz = 2048 PCM bytes per service call (~8/s).
// The backend queues at most 250 ms, so chunks must stay well under that.
export const PCM_SAMPLES_PER_CHUNK = 1024;
export const MAX_IN_FLIGHT = 3;
export const MAX_BACKLOG = 4;
export const MAX_START_BACKLOG = 1;
export const MAX_CONSECUTIVE_ERRORS = 3;
export const UNLOCK_CONFIRM_TIMEOUT_MS = 5000;
export const ERROR_IDLE_RETURN_MS = 4000;
// abb_welcome.talk_pcm16le rejects payloads above 160000 decoded bytes.
export const MAX_PCM_BYTES = 160000;

// ---------------------------------------------------------------------------
// Strings (en built-in default, it selected via hass.language)
// ---------------------------------------------------------------------------

export const STRINGS = {
  en: {
    name_default: "Intercom",
    live: "Live",
    stop: "Stop",
    live_starting: "Starting live view…",
    idle_placeholder: "Press Live to view",
    live_unavailable:
      "Live view is unavailable in this frontend version — open the camera's own dialog instead.",
    ptt: "Hold to talk",
    ptt_blocked: "Start the live view to talk",
    requesting_mic: "Allow microphone access…",
    connecting: "Connecting…",
    talking: "Talking — release to stop",
    mic_denied: "Microphone access denied — allow it in the browser settings",
    https_required:
      "Talkback needs HTTPS: open Home Assistant via HTTPS (e.g. Nabu Casa) or the companion app with an HTTPS URL",
    no_worklet: "This browser does not support AudioWorklet capture",
    unlock: "Unlock",
    unlock_confirm: "Confirm unlock?",
    confirm: "Open",
    cancel: "Cancel",
    unlocking: "Unlocking…",
    unlocked: "Unlock requested",
    ringing: "Ringing",
    audio_on: "Sound on",
    audio_off: "Sound off",
    disconnected: "Home Assistant is disconnected",
    err_service: "Service call failed",
    err_not_ready: "Talkback is not ready — start the live view first",
    err_pickup_disabled: "Pickup is disabled — check the Allow pickup switch",
    err_disarmed: "Streaming is disarmed — press Live to arm it",
    err_missing_scope:
      "Cannot start live view safely — the camera has no config-entry or station identifier",
    err_unlock_target: "The selected unlock button is no longer available",
    error: "Error",
  },
  it: {
    name_default: "Citofono",
    live: "Live",
    stop: "Stop",
    live_starting: "Avvio del live…",
    idle_placeholder: "Premi Live per vedere",
    live_unavailable:
      "Live non disponibile in questa versione del frontend — apri il dialogo della camera.",
    ptt: "Tieni premuto per parlare",
    ptt_blocked: "Avvia il live per parlare",
    requesting_mic: "Consenti l'accesso al microfono…",
    connecting: "Connessione…",
    talking: "Stai parlando — rilascia per terminare",
    mic_denied: "Microfono negato — consentilo nelle impostazioni del browser",
    https_required:
      "Il talkback richiede HTTPS: apri Home Assistant via HTTPS (es. Nabu Casa) o dall'app companion con URL HTTPS",
    no_worklet: "Questo browser non supporta la cattura AudioWorklet",
    unlock: "Apri porta",
    unlock_confirm: "Confermare l'apertura?",
    confirm: "Apri",
    cancel: "Annulla",
    unlocking: "Apertura…",
    unlocked: "Apertura inviata",
    ringing: "Sta suonando",
    audio_on: "Audio attivo",
    audio_off: "Audio spento",
    disconnected: "Home Assistant è disconnesso",
    err_service: "Chiamata al servizio fallita",
    err_not_ready: "Talkback non pronto — avvia prima il live",
    err_pickup_disabled: "Risposta disabilitata — controlla lo switch Allow pickup",
    err_disarmed: "Streaming disarmato — premi Live per armarlo",
    err_missing_scope:
      "Impossibile avviare il live in sicurezza — la camera non espone config entry o stazione",
    err_unlock_target: "Il pulsante di apertura selezionato non è più disponibile",
    error: "Errore",
  },
};

export function pickLanguage(lang) {
  return typeof lang === "string" && lang.toLowerCase().startsWith("it")
    ? "it"
    : "en";
}

// ---------------------------------------------------------------------------
// PCM serialization
// ---------------------------------------------------------------------------

export function b64FromInt16(int16) {
  const bytes = new Uint8Array(int16.length * 2);
  const view = new DataView(bytes.buffer);
  for (let i = 0; i < int16.length; i++) {
    view.setInt16(i * 2, int16[i], true); // explicit little-endian
  }
  let binary = "";
  // String.fromCharCode.apply blows the stack on large arrays; slice it.
  for (let off = 0; off < bytes.length; off += 0x8000) {
    binary += String.fromCharCode.apply(
      null,
      bytes.subarray(off, off + 0x8000)
    );
  }
  return btoa(binary);
}

export class PcmChunker {
  constructor(samplesPerChunk = PCM_SAMPLES_PER_CHUNK) {
    if (samplesPerChunk * 2 > MAX_PCM_BYTES) {
      throw new Error("chunk size exceeds the talk_pcm16le payload limit");
    }
    this.samplesPerChunk = samplesPerChunk;
    this._rest = new Int16Array(0);
  }

  push(block) {
    const merged = new Int16Array(this._rest.length + block.length);
    merged.set(this._rest, 0);
    merged.set(block, this._rest.length);
    const chunks = [];
    let offset = 0;
    while (merged.length - offset >= this.samplesPerChunk) {
      chunks.push(
        b64FromInt16(merged.subarray(offset, offset + this.samplesPerChunk))
      );
      offset += this.samplesPerChunk;
    }
    this._rest = merged.slice(offset);
    return chunks;
  }

  flush() {
    if (this._rest.length === 0) return null;
    const b64 = b64FromInt16(this._rest);
    this._rest = new Int16Array(0);
    return b64;
  }
}

export function makeSessionId(uuidFn) {
  let raw = "";
  if (typeof uuidFn === "function") {
    raw = uuidFn();
  } else if (
    typeof crypto !== "undefined" &&
    typeof crypto.randomUUID === "function"
  ) {
    raw = crypto.randomUUID();
  } else {
    raw = `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
  }
  return `abbcard-${raw}`;
}

// ---------------------------------------------------------------------------
// Environment / errors / registry helpers
// ---------------------------------------------------------------------------

export function capabilityCheck(env) {
  if (!env || !env.isSecureContext) {
    return { ok: false, reason: "insecure-context" };
  }
  if (
    !env.mediaDevices ||
    typeof env.mediaDevices.getUserMedia !== "function"
  ) {
    return { ok: false, reason: "no-media-devices" };
  }
  if (!env.audioWorklet) {
    return { ok: false, reason: "no-audio-worklet" };
  }
  return { ok: true, reason: null };
}

export function supportMessage(reason, strings) {
  if (reason === "insecure-context" || reason === "no-media-devices") {
    return strings.https_required;
  }
  return strings.no_worklet;
}

export function mapServiceError(err, strings) {
  const message = String(
    (err && (err.message || err.error || err.code)) || err || ""
  );
  if (message.includes("talkback is not ready")) return strings.err_not_ready;
  if (message.includes("pickup is disabled")) return strings.err_pickup_disabled;
  if (
    message.includes("streaming is disarmed") ||
    message.includes("abb_streaming_disarmed")
  ) {
    return strings.err_disarmed;
  }
  return message ? `${strings.err_service}: ${message}` : strings.err_service;
}

export function discoverSiblings(hassLike, cameraEntityId) {
  const registry = hassLike && hassLike.entities;
  const camera = registry && registry[cameraEntityId];
  if (
    !camera ||
    !camera.device_id ||
    camera.platform !== "abb_welcome"
  ) {
    return {};
  }
  const unlockCandidates = [];
  const ringCandidates = [];
  for (const [entityId, entry] of Object.entries(registry)) {
    if (!entry || entry.device_id !== camera.device_id) continue;
    if (entry.platform !== "abb_welcome") continue;
    const domain = entityId.split(".")[0];
    const diagnostic =
      entry.entity_category === "diagnostic" ||
      entry.entity_category === "config";
    if (domain === "button" && !diagnostic) {
      unlockCandidates.push([entityId, entry]);
    }
    if (domain === "binary_sensor" && !diagnostic) {
      ringCandidates.push([entityId, entry]);
    }
  }

  // All door stations intentionally belong to the gateway device. Never use
  // candidate count as proof of correlation: on a multi-door gateway, the one
  // enabled button may still belong to another station. New entities expose
  // the raw station_id. Legacy entities fall back to the exact unique-id
  // relationship only when no candidate exposes station metadata.
  let unlockButton;
  const attributes =
    hassLike.states &&
    hassLike.states[cameraEntityId] &&
    hassLike.states[cameraEntityId].attributes;
  const rawStationId = attributes && attributes.station_id;
  const stationKey =
    typeof rawStationId === "string" || typeof rawStationId === "number"
      ? String(rawStationId).trim()
      : "";
  if (stationKey && unlockCandidates.length) {
    const attributed = unlockCandidates.flatMap(([entityId, entry]) => {
      const state = hassLike.states && hassLike.states[entityId];
      const raw = state && state.attributes && state.attributes.station_id;
      const candidateStation =
        typeof raw === "string" || typeof raw === "number"
          ? String(raw).trim()
          : "";
      return candidateStation ? [[entityId, entry, candidateStation]] : [];
    });
    if (attributed.length) {
      const exact = attributed.filter(([, , value]) => value === stationKey);
      if (exact.length === 1) unlockButton = exact[0][0];
    } else if (camera.unique_id) {
      // Camera entity unique ids use camera.py's normalized station key,
      // while door-button unique ids deliberately retain the raw station id.
      const cameraStationKey =
        stationKey
          .toLowerCase()
          .replace(/[^a-z0-9]+/g, "_")
          .replace(/^_+|_+$/g, "") || "station";
      const cameraIndex = Number(attributes && attributes.camera_index);
      const indexedSuffix =
        Number.isInteger(cameraIndex) && cameraIndex > 1
          ? `_cam${cameraIndex}`
          : "";
      const cameraUniqueId = String(camera.unique_id);
      const suffix = `_camera_${cameraStationKey}${indexedSuffix}`;
      if (cameraUniqueId.endsWith(suffix)) {
        const gatewayPrefix = cameraUniqueId.slice(0, -suffix.length);
        if (gatewayPrefix) {
          const expectedUniqueId = `${gatewayPrefix}_${stationKey}`;
          const exact = unlockCandidates.filter(
            ([, entry]) => entry.unique_id === expectedUniqueId
          );
          if (exact.length === 1) unlockButton = exact[0][0];
        }
      }
    }
  }

  // Ringing is gateway-wide today. Ambiguity must degrade to no automatic
  // choice, just like unlock, rather than wiring an unrelated sensor.
  const ringSensor =
    ringCandidates.length === 1 ? ringCandidates[0][0] : undefined;
  return { unlockButton, ringSensor };
}

export function resolveEntryId(hassLike, cameraEntityId) {
  const camera =
    hassLike && hassLike.entities && hassLike.entities[cameraEntityId];
  const state = hassLike && hassLike.states && hassLike.states[cameraEntityId];
  const candidates = [
    state && state.attributes && state.attributes.config_entry_id,
    camera && camera.config_entry_id,
  ];
  for (const value of candidates) {
    const entryId = typeof value === "string" ? value.trim() : "";
    if (entryId) return entryId;
  }
  if (!camera || !camera.device_id) return undefined;
  const device = hassLike.devices && hassLike.devices[camera.device_id];
  const entryId = device && device.primary_config_entry;
  return typeof entryId === "string" && entryId.trim()
    ? entryId.trim()
    : undefined;
}

export function resolveStationId(hassLike, cameraEntityId, config = {}) {
  const state = hassLike && hassLike.states && hassLike.states[cameraEntityId];
  const registry =
    hassLike && hassLike.entities && hassLike.entities[cameraEntityId];
  const candidates = [
    state && state.attributes && state.attributes.station_id,
    registry && registry.station_id,
    config && config.station_id,
  ];
  for (const value of candidates) {
    const stationId =
      typeof value === "string" || typeof value === "number"
        ? String(value).trim()
        : "";
    if (stationId) return stationId;
  }
  return undefined;
}

export function resolveArmScope(hassLike, cameraEntityId, config = {}) {
  const registry = hassLike && hassLike.entities;
  const cameraMetadata = registry && registry[cameraEntityId];
  if (cameraMetadata && cameraMetadata.platform !== "abb_welcome") {
    return null;
  }
  const explicitEntry =
    config && typeof config.entry_id === "string"
      ? config.entry_id.trim()
      : "";
  const inferredEntry = resolveEntryId(hassLike, cameraEntityId);
  if (explicitEntry && inferredEntry && explicitEntry !== inferredEntry) {
    return null;
  }
  const entryId = inferredEntry || explicitEntry;
  const explicitStation =
    config &&
    (typeof config.station_id === "string" ||
      typeof config.station_id === "number")
      ? String(config.station_id).trim()
      : "";
  const inferredStation = resolveStationId(hassLike, cameraEntityId);
  if (
    explicitStation &&
    inferredStation &&
    explicitStation !== inferredStation
  ) {
    return null;
  }
  const stationId = inferredStation || explicitStation;
  if (!entryId || !stationId) return null;
  return { entry_id: entryId, station_id: stationId };
}

export function ringMatchesStation(ringState, stationId) {
  const target =
    typeof stationId === "string" || typeof stationId === "number"
      ? String(stationId).trim()
      : "";
  if (!target || !ringState || ringState.state !== "on") return false;
  const attributes = ringState.attributes || {};
  const source = String(
    attributes.station_id || attributes.caller_user || ""
  ).trim();
  return !!source && source === target;
}

export function entitySuggestion(hass, entityId) {
  if (typeof entityId !== "string" || !entityId.startsWith("camera.")) {
    return null;
  }
  const entry = hass && hass.entities && hass.entities[entityId];
  if (!entry || entry.platform !== "abb_welcome") return null;
  const config = { type: `custom:${CARD_TAG}`, camera: entityId };
  const siblings = discoverSiblings(hass, entityId);
  if (siblings.unlockButton) config.unlock_button = siblings.unlockButton;
  if (siblings.ringSensor) config.ring_sensor = siblings.ringSensor;
  return { config };
}

// ---------------------------------------------------------------------------
// Unlock confirmation state machine
// ---------------------------------------------------------------------------

export class UnlockConfirm {
  constructor(ports) {
    this._press = ports.pressButton;
    this._snapshotTarget = ports.snapshotTarget || null;
    this._validateTarget = ports.validateTarget || (() => true);
    this._invalidTargetMessage =
      ports.invalidTargetMessage || "unlock target is no longer available";
    this._setTimeout = ports.setTimeout;
    this._clearTimeout = ports.clearTimeout;
    this._onState = ports.onState || (() => {});
    this._timeoutMs = ports.timeoutMs ?? UNLOCK_CONFIRM_TIMEOUT_MS;
    this.state = "idle"; // idle | confirm | busy | error
    this.errorText = "";
    this._timer = null;
    this._generation = 0;
    this._disposed = false;
    this._target = null;
  }

  _set(state, errorText = "") {
    if (this._disposed) return;
    this.state = state;
    this.errorText = errorText;
    this._onState(state, errorText);
  }

  _clearTimer() {
    if (this._timer !== null) {
      this._clearTimeout(this._timer);
      this._timer = null;
    }
  }

  tap() {
    if (this._disposed) return;
    if (this.state === "busy" || this.state === "confirm") return;
    this._clearTimer();
    const target = this._snapshotTarget ? this._snapshotTarget() : undefined;
    if (this._snapshotTarget && !target) return false;
    this._target = target;
    const generation = ++this._generation;
    this._set("confirm");
    this._timer = this._setTimeout(() => {
      this._timer = null;
      if (
        !this._disposed &&
        this._generation === generation &&
        this.state === "confirm"
      ) {
        this._target = null;
        this._set("idle");
      }
    }, this._timeoutMs);
    return true;
  }

  cancel() {
    if (this._disposed) return;
    if (this.state !== "confirm") return;
    this._clearTimer();
    this._target = null;
    this._set("idle");
  }

  async confirm() {
    if (this._disposed || this.state !== "confirm") return false;
    this._clearTimer();
    const generation = this._generation;
    const target = this._target;
    if (!this._validateTarget(target)) {
      this._target = null;
      this._set("error", this._invalidTargetMessage);
      return false;
    }
    this._set("busy");
    try {
      await this._press(target);
      if (this._disposed || this._generation !== generation) return false;
      this._target = null;
      this._set("idle");
      return true;
    } catch (err) {
      if (this._disposed || this._generation !== generation) return false;
      this._target = null;
      // Never retry: an uncertain unlock may already have opened the door.
      this._set("error", String((err && err.message) || err));
      return false;
    }
  }

  dispose() {
    this._clearTimer();
    this._disposed = true;
    this._generation++;
    this._target = null;
  }
}

// ---------------------------------------------------------------------------
// Talkback (push-to-talk) state machine
// ---------------------------------------------------------------------------

export class TalkbackMachine {
  constructor(ports) {
    this._serviceFactory =
      ports.serviceFactory || (() => ports.callService); // frozen per hold
    this._holdService = null;
    this._mic = ports.mic; // { granted(), acquire(), release() }
    this._capture = ports.capture; // { start(onBlock), stop() }
    this._teardownAudio = ports.teardownAudio || (() => {});
    this._uuid = ports.uuid || makeSessionId;
    this._setTimeout = ports.setTimeout;
    this._clearTimeout = ports.clearTimeout;
    this._onState = ports.onState || (() => {});
    this.entityId = ports.entityId || "";

    this.state = "blocked";
    this.detail = "";
    this.droppedChunks = 0;

    this._supported = true;
    this._supportReason = null;
    this._micDenied = false;
    this._ready = false;
    this._holding = false;
    this._holdToken = 0;
    this._sessionId = "";
    this._chunker = null;
    this._backlog = [];
    this._inFlight = 0;
    this._consecutiveErrors = 0;
    this._captureActive = false;
    this._talkStartToken = 0;
    this._stopSentToken = 0;
    this._postStartStopToken = 0;
    this._errorTimer = null;
    this._lifecycleGeneration = 0;
    this._disposed = false;
  }

  // -- external condition updates ------------------------------------------

  setSupport(check) {
    if (this._disposed) return;
    this._supported = !!(check && check.ok);
    this._supportReason = check ? check.reason : "unknown";
    if (!this._holding) this._refreshIdle();
  }

  setReady(ready) {
    if (this._disposed) return;
    const next = !!ready;
    if (next === this._ready) return;
    this._ready = next;
    if (!next && this._holding) {
      this.notify("talkback-lost");
    } else if (!this._holding) {
      this._refreshIdle();
    }
  }

  // -- state plumbing ------------------------------------------------------

  _set(state, detail = "") {
    if (this._disposed) return;
    this.state = state;
    this.detail = detail;
    this._onState(state, detail);
  }

  _idleState() {
    if (!this._supported) return "unsupported";
    if (this._micDenied) return "mic_denied";
    if (!this._ready) return "blocked";
    return "idle";
  }

  _refreshIdle() {
    if (this._disposed) return;
    if (this.state === "error" && this._errorTimer !== null) return;
    this._set(this._idleState(), "");
  }

  get supportReason() {
    return this._supportReason;
  }

  _data(sessionId = this._sessionId) {
    return {
      entity_id: this.entityId,
      talkback_session_id: sessionId,
    };
  }

  _callService(service, data, transport = this._holdService) {
    if (typeof transport !== "function") {
      return Promise.reject(new Error("Home Assistant is disconnected"));
    }
    try {
      return Promise.resolve(transport(service, data));
    } catch (err) {
      return Promise.reject(err);
    }
  }

  _armErrorTimer() {
    this._clearErrorTimer();
    const generation = this._lifecycleGeneration;
    this._errorTimer = this._setTimeout(() => {
      this._errorTimer = null;
      if (
        !this._disposed &&
        generation === this._lifecycleGeneration &&
        this.state === "error"
      ) {
        this._refreshIdle();
      }
    }, ERROR_IDLE_RETURN_MS);
  }

  _clearErrorTimer() {
    if (this._errorTimer !== null) {
      this._clearTimeout(this._errorTimer);
      this._errorTimer = null;
    }
  }

  _stopCapture() {
    if (!this._captureActive) return;
    this._captureActive = false;
    this._capture.stop();
  }

  // -- hold lifecycle ------------------------------------------------------

  async press() {
    if (this._disposed) return;
    if (this._holding || this.state === "stopping") return;
    if (this.state === "error") this._clearErrorTimer();
    // A press after mic_denied retries the permission prompt on purpose.
    if (!this._supported || !this._ready) {
      this._refreshIdle();
      return;
    }
    const token = ++this._holdToken;
    const generation = this._lifecycleGeneration;
    const isCurrent = () =>
      !this._disposed &&
      generation === this._lifecycleGeneration &&
      token === this._holdToken &&
      this._holding;
    this._holding = true;
    const holdService = this._serviceFactory();
    this._holdService = holdService;
    this._stopSentToken = 0;
    this._postStartStopToken = 0;

    if (!this._mic.granted()) {
      this._set("requesting_mic");
      try {
        const acquired = await this._mic.acquire(isCurrent);
        if (acquired === false) {
          if (isCurrent()) {
            this._holding = false;
            this._mic.release();
            this._refreshIdle();
          }
          return;
        }
        if (!isCurrent()) {
          this._mic.release();
          return;
        }
        this._micDenied = false;
      } catch (err) {
        if (!isCurrent()) return;
        this._holding = false;
        this._mic.release();
        this._micDenied = !!(err && err.name === "NotAllowedError");
        if (token !== this._holdToken || this._micDenied) {
          this._refreshIdle();
        } else {
          this._set("error", String((err && err.message) || err));
          this._armErrorTimer();
        }
        return;
      }
    }

    this._set("starting");
    const sessionId = this._uuid();
    this._sessionId = sessionId;
    this._chunker = new PcmChunker(PCM_SAMPLES_PER_CHUNK);
    this._backlog = [];
    this._inFlight = 0;
    this._consecutiveErrors = 0;

    try {
      const started = await this._capture.start(
        (block) => this._onBlock(token, block),
        isCurrent
      );
      if (started === false) {
        if (isCurrent()) {
          this._holding = false;
          this._mic.release();
          this._refreshIdle();
        }
        return;
      }
      this._captureActive = true;
    } catch (err) {
      if (!isCurrent()) return;
      this._holding = false;
      this._mic.release();
      this._set("error", String((err && err.message) || err));
      this._armErrorTimer();
      return;
    }
    if (!isCurrent()) {
      this._stopCapture();
      this._mic.release();
      return;
    }

    let startErr = null;
    this._talkStartToken = token;
    try {
      await this._callService("talk_start", this._data(sessionId), holdService);
    } catch (err) {
      startErr = err;
    }
    if (this._talkStartToken === token) this._talkStartToken = 0;
    if (!isCurrent()) {
      // The event that invalidated this hold already released its resources.
      // A late completion must never touch capture/mic/UI belonging to a newer
      // hold; it may only compensate the old owner-scoped talk_start. A rejected
      // transport Promise is also uncertain: the backend side effect may have
      // happened before the response failed.
      this._sendTalkStop(token, sessionId, true, holdService);
      return;
    }
    if (startErr) {
      this._holding = false;
      this._sendTalkStop(token, sessionId, true, holdService);
      this._stopCapture();
      this._mic.release();
      this._set("error", String((startErr && startErr.message) || startErr));
      this._armErrorTimer();
      return;
    }
    // talk_start alone is not talkback: stay in "connecting" until the first
    // PCM chunk is accepted by the backend.
    this._set("awaiting_first_pcm");
    this._pump();
  }

  _onBlock(token, block) {
    if (token !== this._holdToken || !this._holding) return;
    if (
      this.state !== "starting" &&
      this.state !== "awaiting_first_pcm" &&
      this.state !== "talking"
    ) {
      return;
    }
    if (!block || !block.length) return;
    for (const b64 of this._chunker.push(block)) this._enqueue(b64);
  }

  _enqueue(b64) {
    if (
      this.state === "starting" &&
      this._backlog.length >= MAX_START_BACKLOG
    ) {
      // Preserve the beginning of the utterance while talk_start is pending.
      // Later live blocks will resume once the bounded startup buffer drains.
      this.droppedChunks++;
      return;
    }
    this._backlog.push(b64);
    while (this._backlog.length > MAX_BACKLOG) {
      this._backlog.shift();
      this.droppedChunks++;
    }
    if (this.state !== "starting") this._pump();
  }

  _pump() {
    while (this._inFlight < MAX_IN_FLIGHT && this._backlog.length) {
      const b64 = this._backlog.shift();
      const token = this._holdToken;
      const transport = this._holdService;
      this._inFlight++;
      this._callService("talk_pcm16le", {
        ...this._data(),
        pcm16le: b64,
      }, transport).then(
        () => {
          if (token !== this._holdToken) return;
          this._inFlight--;
          this._consecutiveErrors = 0;
          if (
            token === this._holdToken &&
            this._holding &&
            this.state === "awaiting_first_pcm"
          ) {
            this._set("talking");
          }
          this._pump();
        },
        (err) => {
          if (token !== this._holdToken) return;
          this._inFlight--;
          this._consecutiveErrors++;
          if (
            token === this._holdToken &&
            this._holding &&
            this._consecutiveErrors >= MAX_CONSECUTIVE_ERRORS
          ) {
            this._abortHold(String((err && err.message) || err));
          } else {
            this._pump();
          }
        }
      );
    }
  }

  _abortHold(detail) {
    this._holding = false;
    this._holdToken++;
    this._backlog = [];
    this._stopCapture();
    this._sendTalkStop(this._holdToken - 1, this._sessionId);
    this._mic.release();
    this._set("error", detail);
    this._armErrorTimer();
  }

  _sendTalkStop(
    token,
    sessionId = this._sessionId,
    postStart = false,
    transport = this._holdService
  ) {
    if (!token) return;
    if (postStart) {
      if (this._postStartStopToken === token) return;
      this._postStartStopToken = token;
    } else {
      if (this._stopSentToken === token) return;
      this._stopSentToken = token;
    }
    try {
      this._callService("talk_stop", this._data(sessionId), transport).catch(
        () => {}
      );
    } catch (_err) {
      /* the owner-scoped stop is best-effort during teardown */
    }
  }

  notify(event) {
    if (this._disposed) return;
    const hard =
      event === "disconnected" ||
      event === "config-changed" ||
      event === "hass-disconnected";
    if (hard) this._lifecycleGeneration++;
    if (this._holding) {
      this._stopHold(event);
    }
    if (hard) {
      this._teardownAll();
      this._disposed = true;
    }
  }

  _stopHold(reason) {
    if (!this._holding) return;
    const state = this.state;
    const token = this._holdToken;
    this._holding = false;
    this._holdToken++;
    if (state === "requesting_mic") {
      this._set("stopping");
      this._refreshIdle();
      this._mic.release();
      return;
    }
    if (state === "starting") {
      // Stop the actual worklet immediately. The in-flight continuation owns
      // the compensating talk_stop if talk_start eventually succeeds.
      this._stopCapture();
      this._backlog = [];
      this._set("stopping");
      if (this._talkStartToken === token) {
        this._sendTalkStop(token, this._sessionId);
      }
      this._mic.release();
      this._refreshIdle();
      return;
    }
    if (state === "awaiting_first_pcm" || state === "talking") {
      this._set("stopping");
      this._backlog = [];
      this._sendTalkStop(token, this._sessionId);
      this._stopCapture();
      this._mic.release();
      this._refreshIdle();
    }
  }

  _teardownAll() {
    this._stopCapture();
    this._clearErrorTimer();
    this._mic.release();
    this._teardownAudio();
    this._chunker = null;
    this._backlog = [];
  }

  dispose(reason = "disconnected") {
    this.notify(reason);
  }
}

// ---------------------------------------------------------------------------
// Home Assistant WebRTC signaling (pure, dependency-injected controller)
// ---------------------------------------------------------------------------

export class WebRtcSession {
  constructor(ports) {
    this.entityId = ports.entityId;
    this._callWS = ports.callWS;
    this._subscribeMessage = ports.subscribeMessage;
    this._createPeerConnection = ports.createPeerConnection;
    this._createMediaStream = ports.createMediaStream;
    this._onStream = ports.onStream || (() => {});
    this._onError = ports.onError || (() => {});
    this._peer = null;
    this._remoteStream = null;
    this._unsubscribe = null;
    this._sessionId = "";
    this._localCandidates = [];
    this._remoteCandidates = [];
    this._remoteDescriptionSet = false;
    this._generation = 0;
  }

  async start() {
    this.stop();
    const generation = this._generation;
    try {
      const clientConfig = await this._callWS({
        type: "camera/webrtc/get_client_config",
        entity_id: this.entityId,
      });
      if (generation !== this._generation) return false;

      const peer = this._createPeerConnection(clientConfig.configuration);
      this._peer = peer;
      this._remoteStream = this._createMediaStream();
      if (clientConfig.dataChannel) {
        peer.createDataChannel(clientConfig.dataChannel);
      }
      peer.onicecandidate = (event) =>
        this._handleLocalCandidate(event, generation);
      peer.oniceconnectionstatechange = () => {
        if (peer.iceConnectionState === "failed") {
          this._fail(new Error("WebRTC ICE connection failed"), generation);
        }
      };
      peer.ontrack = (event) => {
        if (generation !== this._generation || !this._remoteStream) return;
        // Always retain both tracks. Home Assistant's current internal player
        // drops audio here when mounted muted, making a later unmute unable to
        // recover street audio.
        this._remoteStream.addTrack(event.track);
        this._onStream(this._remoteStream, event.track);
      };

      peer.addTransceiver("audio", { direction: "recvonly" });
      peer.addTransceiver("video", { direction: "recvonly" });
      const offer = await peer.createOffer({
        offerToReceiveAudio: true,
        offerToReceiveVideo: true,
      });
      if (generation !== this._generation) return false;
      await peer.setLocalDescription(offer);
      if (generation !== this._generation) return false;

      const unsubscribe = this._subscribeMessage(
        (event) => {
          this._handleOfferEvent(event, generation).catch((err) =>
            this._fail(err, generation)
          );
        },
        {
          type: "camera/webrtc/offer",
          entity_id: this.entityId,
          offer: offer.sdp,
        }
      );
      this._unsubscribe = Promise.resolve(unsubscribe);
      await this._unsubscribe;
      if (generation !== this._generation) return false;
      return true;
    } catch (err) {
      this._fail(err, generation);
      return false;
    }
  }

  async _handleOfferEvent(event, generation) {
    if (generation !== this._generation || !event) return;
    if (event.type === "session") {
      this._sessionId = event.session_id;
      const candidates = this._localCandidates;
      this._localCandidates = [];
      await Promise.all(
        candidates.map((candidate) => this._sendLocalCandidate(candidate))
      );
      return;
    }
    if (event.type === "answer") {
      if (!this._peer || ["stable", "closed"].includes(this._peer.signalingState)) {
        return;
      }
      await this._peer.setRemoteDescription({
        type: "answer",
        sdp: event.answer,
      });
      if (generation !== this._generation || !this._peer) return;
      this._remoteDescriptionSet = true;
      const candidates = this._remoteCandidates;
      this._remoteCandidates = [];
      await Promise.all(
        candidates.map((candidate) => this._peer.addIceCandidate(candidate))
      );
      return;
    }
    if (event.type === "candidate" && this._peer) {
      const candidate = { ...event.candidate };
      if (candidate.sdpMid == null && candidate.sdpMLineIndex == null) {
        candidate.sdpMid = "0";
      }
      if (!this._remoteDescriptionSet) {
        this._remoteCandidates.push(candidate);
      } else {
        await this._peer.addIceCandidate(candidate);
      }
      return;
    }
    if (event.type === "error") {
      throw new Error(event.message || event.code || "WebRTC signaling failed");
    }
  }

  _handleLocalCandidate(event, generation) {
    if (
      generation !== this._generation ||
      !event ||
      !event.candidate ||
      !event.candidate.candidate
    ) {
      return;
    }
    const candidate =
      typeof event.candidate.toJSON === "function"
        ? event.candidate.toJSON()
        : event.candidate;
    if (!this._sessionId) {
      this._localCandidates.push(candidate);
      return;
    }
    this._sendLocalCandidate(candidate).catch((err) =>
      this._fail(err, generation)
    );
  }

  _sendLocalCandidate(candidate) {
    return this._callWS({
      type: "camera/webrtc/candidate",
      entity_id: this.entityId,
      session_id: this._sessionId,
      candidate,
    });
  }

  _fail(err, generation) {
    if (generation !== this._generation) return;
    const message = String((err && err.message) || err || "WebRTC failed");
    this.stop();
    this._onError(message);
  }

  stop() {
    this._generation++;
    const unsubscribe = this._unsubscribe;
    this._unsubscribe = null;
    if (unsubscribe) {
      unsubscribe.then((fn) => {
        if (typeof fn === "function") fn();
      }).catch(() => {});
    }
    if (this._remoteStream) {
      for (const track of this._remoteStream.getTracks()) track.stop();
      this._remoteStream = null;
    }
    if (this._peer) {
      this._peer.onicecandidate = null;
      this._peer.oniceconnectionstatechange = null;
      this._peer.ontrack = null;
      this._peer.close();
      this._peer = null;
    }
    this._sessionId = "";
    this._localCandidates = [];
    this._remoteCandidates = [];
    this._remoteDescriptionSet = false;
  }
}

// ---------------------------------------------------------------------------
// Custom element (browser only)
// ---------------------------------------------------------------------------

const BaseElement = typeof HTMLElement === "undefined" ? class {} : HTMLElement;

// Hand-drawn geometric glyphs (hexagon speaker cone + arcs/lines), not traced
// from any icon set — safe to inline without attribution.
const SPEAKER_ON_SVG = `
  <svg viewBox="0 0 24 24" width="22" height="22" aria-hidden="true" focusable="false">
    <polygon points="3,9 7,9 12,4 12,20 7,15 3,15" fill="currentColor"/>
    <path d="M15.5 8.5a5 5 0 0 1 0 7" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"/>
    <path d="M18 6a9 9 0 0 1 0 12" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"/>
  </svg>
`;
const SPEAKER_OFF_SVG = `
  <svg viewBox="0 0 24 24" width="22" height="22" aria-hidden="true" focusable="false">
    <polygon points="3,9 7,9 12,4 12,20 7,15 3,15" fill="currentColor"/>
    <path d="M16 9l5 5M21 9l-5 5" stroke="currentColor" stroke-width="2" stroke-linecap="round"/>
  </svg>
`;
const PLACEHOLDER_ICON_SVG = `
  <svg viewBox="0 0 24 24" width="40" height="40" aria-hidden="true" focusable="false">
    <rect x="2.5" y="7" width="13" height="10" rx="2" fill="none" stroke="currentColor" stroke-width="1.6"/>
    <circle cx="9" cy="12" r="2.4" fill="none" stroke="currentColor" stroke-width="1.6"/>
    <path d="M16.5 10.2l5-2.7v9l-5-2.7z" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linejoin="round"/>
  </svg>
`;

const CARD_CSS = `
  :host { display: block; }
  ha-card { overflow: hidden; }
  .header {
    display: flex; align-items: center; justify-content: space-between;
    gap: 12px; padding: 12px 16px 8px;
  }
  .name {
    min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
    font-size: 1.1em; font-weight: 500; color: var(--primary-text-color);
  }
  .header-meta {
    display: inline-flex; align-items: center; justify-content: flex-end;
    gap: 8px; min-width: 0;
  }
  .version-badge {
    flex: 0 0 auto; padding: 2px 7px; border-radius: 10px;
    background: var(--secondary-background-color, #333);
    color: var(--secondary-text-color, #aaa);
    font-size: 0.72em; line-height: 1.35; font-variant-numeric: tabular-nums;
  }
  .ring-badge {
    display: inline-flex; align-items: center; gap: 6px;
    background: var(--warning-color, #ffa600); color: var(--text-primary-color, #fff);
    border-radius: 12px; padding: 2px 10px; font-size: 0.85em;
    animation: abb-pulse 1s ease-in-out infinite alternate;
  }
  @keyframes abb-pulse { from { opacity: 1; } to { opacity: 0.55; } }
  @media (prefers-reduced-motion: reduce) { .ring-badge { animation: none; } }
  .media {
    position: relative; background: #000; aspect-ratio: 16 / 9;
    display: flex; align-items: center; justify-content: center;
  }
  .media > * { width: 100%; height: 100%; }
  .media > video { display: block; object-fit: contain; background: #000; }
  .placeholder {
    display: flex; flex-direction: column; align-items: center; justify-content: center;
    gap: 8px; color: rgba(255, 255, 255, 0.65);
  }
  .placeholder svg { opacity: 0.8; }
  .placeholder-text { font-size: 0.9em; }
  .status {
    min-height: 1.4em; padding: 6px 16px 0; font-size: 0.92em;
    color: var(--secondary-text-color);
  }
  .status.error { color: var(--error-color, #b3261e); }
  .controls {
    display: flex; flex-wrap: wrap; gap: 8px; padding: 10px 16px 16px;
  }
  button.btn {
    min-height: 44px; min-width: 44px; padding: 0 16px;
    border: 1px solid var(--divider-color, #444); border-radius: 10px;
    background: var(--secondary-background-color, #333);
    color: var(--primary-text-color, #eee);
    font: inherit; cursor: pointer;
    touch-action: none; user-select: none; -webkit-user-select: none;
  }
  button.btn:focus-visible {
    outline: 2px solid var(--primary-color, #03a9f4); outline-offset: 2px;
  }
  button.btn[disabled] { opacity: 0.5; cursor: not-allowed; }
  button.icon-btn {
    display: inline-flex; align-items: center; justify-content: center;
    padding: 0; width: 44px;
  }
  button.icon-btn svg { display: block; }
  button.live-btn.active { background: var(--primary-color, #03a9f4); color: #fff; }
  button.audio-btn.active { background: var(--primary-color, #03a9f4); color: #fff; }
  button.audio-btn.attention {
    border-color: var(--warning-color, #ffa600);
    color: var(--warning-color, #ffa600);
  }
  button.ptt-btn { flex: 1 1 40%; }
  button.ptt-btn.talking {
    background: var(--success-color, #0f9d58); color: #fff;
    border-color: var(--success-color, #0f9d58);
  }
  button.ptt-btn.connecting { background: var(--warning-color, #ffa600); color: #fff; }
  button.unlock-btn { border-color: var(--error-color, #b3261e); }
  .confirm-wrap { display: inline-flex; gap: 8px; align-items: center; }
  .confirm-label { font-size: 0.92em; color: var(--primary-text-color); }
  button.confirm-yes { background: var(--error-color, #b3261e); color: #fff; }
  .hidden { display: none !important; }
`;

export class AbbWelcomeIntercomCard extends BaseElement {
  constructor() {
    super();
    this._config = null;
    this._hass = null;
    this._strings = STRINGS.en;
    this._live = false; // false | "starting" | true
    this._liveGeneration = 0;
    this._armLease = null;
    this._audioUnmuted = false;
    this._playerEl = null;
    this._webRtc = null;
    this._machine = null;
    this._unlock = null;
    this._audioResources = null;
    this._audioResourceGeneration = 0;
    this._statusOverride = "";
    this._statusOverrideError = false;
    this._statusTimer = null;
    this._built = false;
    this._windowListeners = null;
  }

  // -- Lovelace card API ---------------------------------------------------

  setConfig(config) {
    if (
      !config ||
      typeof config.camera !== "string" ||
      !config.camera.startsWith("camera.")
    ) {
      throw new Error(
        'abb-welcome-intercom-card: "camera" must be a camera entity id'
      );
    }
    const isChange = !!this._config;
    if (isChange) {
      if (this._machine) this._machine.dispose("config-changed");
      this._machine = null;
      this._stopLive();
    }
    this._config = { ...config };
    this._buildMachines();
    this._render();
  }

  getCardSize() {
    return 5;
  }

  getGridOptions() {
    return { columns: 12, min_columns: 6 };
  }

  static getConfigForm() {
    return {
      schema: [
        {
          name: "camera",
          required: true,
          selector: { entity: { domain: "camera" } },
        },
        { name: "name", selector: { text: {} } },
        {
          name: "unlock_button",
          selector: { entity: { domain: "button" } },
        },
        {
          name: "ring_sensor",
          selector: { entity: { domain: "binary_sensor" } },
        },
        { name: "station_id", selector: { text: {} } },
      ],
    };
  }

  static getStubConfig(hass, entities = [], entitiesFallback = []) {
    const pool = [...entities, ...entitiesFallback];
    const isAbbCamera = (id) =>
      typeof id === "string" &&
      id.startsWith("camera.") &&
      hass &&
      hass.entities &&
      hass.entities[id] &&
      hass.entities[id].platform === "abb_welcome";
    let camera = pool.find(isAbbCamera);
    if (!camera && hass && hass.entities) {
      camera = Object.keys(hass.entities).find(isAbbCamera);
    }
    const config = { camera: camera || "" };
    if (camera) {
      const siblings = discoverSiblings(hass, camera);
      if (siblings.unlockButton) config.unlock_button = siblings.unlockButton;
      if (siblings.ringSensor) config.ring_sensor = siblings.ringSensor;
    }
    return config;
  }

  set hass(hass) {
    const previous = this._hass;
    this._hass = hass;
    if (!this._config) return;
    if (!hass) {
      if (this._machine) this._machine.dispose("hass-disconnected");
      this._machine = null;
      if (this._unlock) this._unlock.dispose();
      this._unlock = null;
      if (this._live) this._stopLive();
      this._render();
      return;
    }
    const language =
      hass.language || (hass.locale && hass.locale.language) || "en";
    this._strings = STRINGS[pickLanguage(language)];

    const connected =
      hass.connected !== false &&
      !(hass.connection && hass.connection.connected === false);
    const wasConnected =
      !!previous &&
      (previous.connected !== false &&
        !(previous.connection && previous.connection.connected === false));
    if (!connected) {
      if (this._machine) this._machine.dispose("hass-disconnected");
      this._machine = null;
      if (this._unlock) this._unlock.dispose();
      this._unlock = null;
      if (this._live) this._stopLive();
      if (wasConnected) {
        this._flashStatus(this._strings.disconnected, true);
      }
    } else {
      if (!wasConnected) this._clearDisconnectedStatus();
      if (!this._machine) this._buildMachines();
      else if (!this._unlock) this._buildUnlockMachine();
    }

    const stateObj = hass.states && hass.states[this._config.camera];
    if (this._machine) {
      const ready = !!(
        this._live === true &&
        stateObj &&
        stateObj.attributes &&
        stateObj.attributes.talkback_ready === true
      );
      this._machine.setReady(ready);
    }
    this._render();
  }

  get hass() {
    return this._hass;
  }

  // -- lifecycle -----------------------------------------------------------

  connectedCallback() {
    this._build();
    if (this._config && !this._machine) this._buildMachines();
    else if (this._config && !this._unlock) this._buildUnlockMachine();
    if (this._windowListeners) return;
    const onPointerUp = () => this._machine && this._machine.notify("pointerup");
    const onBlur = () => this._machine && this._machine.notify("window-blur");
    const onVisibility = () => this._handleVisibilityChange();
    window.addEventListener("pointerup", onPointerUp);
    window.addEventListener("blur", onBlur);
    document.addEventListener("visibilitychange", onVisibility);
    this._windowListeners = { onPointerUp, onBlur, onVisibility };
    this._render();
  }

  disconnectedCallback() {
    if (this._machine) this._machine.dispose("disconnected");
    this._machine = null;
    if (this._unlock) this._unlock.dispose();
    this._unlock = null;
    this._stopLive();
    if (this._windowListeners) {
      window.removeEventListener("pointerup", this._windowListeners.onPointerUp);
      window.removeEventListener("blur", this._windowListeners.onBlur);
      document.removeEventListener(
        "visibilitychange",
        this._windowListeners.onVisibility
      );
      this._windowListeners = null;
    }
    if (this._statusTimer !== null) {
      window.clearTimeout(this._statusTimer);
      this._statusTimer = null;
    }
    this._statusOverride = "";
    this._statusOverrideError = false;
  }

  // -- machines ------------------------------------------------------------

  _buildMachines() {
    if (this._machine) this._machine.dispose();
    if (this._unlock) this._unlock.dispose();
    const connected =
      !this._hass ||
      (this._hass.connected !== false &&
        !(
          this._hass.connection &&
          this._hass.connection.connected === false
        ));
    if (!connected) {
      this._machine = null;
      this._unlock = null;
      return;
    }
    const resources = {
      generation: ++this._audioResourceGeneration,
      micStream: null,
      audioCtx: null,
      workletLoaded: false,
      captureNodes: null,
      disposed: false,
    };
    this._audioResources = resources;
    const rerender = () => this._render();
    this._machine = new TalkbackMachine({
      entityId: this._config.camera,
      serviceFactory: () => {
        const hass = this._hass;
        if (!hass || typeof hass.callService !== "function") return null;
        return (service, data) =>
          hass.callService("abb_welcome", service, data);
      },
      callService: (service, data) => {
        const hass = this._hass;
        if (!hass || typeof hass.callService !== "function") {
          return Promise.reject(new Error("Home Assistant is disconnected"));
        }
        return hass.callService("abb_welcome", service, data);
      },
      mic: {
        granted: () =>
          !!resources.micStream &&
          resources.micStream
            .getTracks()
            .some((track) => track.readyState === "live"),
        acquire: async (isCurrent) => {
          const stream = await navigator.mediaDevices.getUserMedia({
            audio: {
              channelCount: 1,
              echoCancellation: true,
              noiseSuppression: true,
              autoGainControl: true,
            },
            video: false,
          });
          if (
            resources.disposed ||
            this._audioResources !== resources ||
            (typeof isCurrent === "function" && !isCurrent())
          ) {
            for (const track of stream.getTracks()) track.stop();
            return false;
          }
          resources.micStream = stream;
          return true;
        },
        release: () => {
          // AudioContext is opened synchronously in the user gesture. Quiesce
          // it on every terminal path, including permission denial or release
          // while getUserMedia/worklet setup is still pending.
          this._captureStop(resources);
          const stream = resources.micStream;
          resources.micStream = null;
          if (!stream) return;
          for (const track of stream.getTracks()) track.stop();
        },
      },
      capture: {
        start: (onBlock, isCurrent) =>
          this._captureStart(resources, onBlock, isCurrent),
        stop: () => this._captureStop(resources),
      },
      teardownAudio: () => this._teardownAudio(resources),
      setTimeout: (fn, ms) => window.setTimeout(fn, ms),
      clearTimeout: (id) => window.clearTimeout(id),
      onState: rerender,
    });
    this._machine.setSupport(
      capabilityCheck({
        isSecureContext:
          typeof window !== "undefined" && window.isSecureContext,
        mediaDevices:
          typeof navigator !== "undefined" ? navigator.mediaDevices : undefined,
        audioWorklet:
          typeof AudioWorkletNode !== "undefined" &&
          typeof AudioContext !== "undefined",
      })
    );
    this._buildUnlockMachine();
  }

  _buildUnlockMachine() {
    if (!this._config) return;
    if (this._unlock) this._unlock.dispose();
    const connected =
      !this._hass ||
      (this._hass.connected !== false &&
        !(
          this._hass.connection &&
          this._hass.connection.connected === false
        ));
    if (!connected) {
      this._unlock = null;
      return;
    }
    const rerender = () => this._render();
    this._unlock = new UnlockConfirm({
      snapshotTarget: () => this._snapshotUnlockEntity(),
      validateTarget: (entityId) => this._isUnlockEntityValid(entityId),
      invalidTargetMessage: this._strings.err_unlock_target,
      pressButton: (entityId) => {
        const hass = this._hass;
        if (
          !hass ||
          typeof hass.callService !== "function" ||
          !this._isUnlockEntityValid(entityId)
        ) {
          return Promise.reject(new Error(this._strings.err_unlock_target));
        }
        return hass.callService("button", "press", { entity_id: entityId });
      },
      setTimeout: (fn, ms) => window.setTimeout(fn, ms),
      clearTimeout: (id) => window.clearTimeout(id),
      onState: rerender,
    });
  }

  _clearDisconnectedStatus() {
    if (
      ![STRINGS.en.disconnected, STRINGS.it.disconnected].includes(
        this._statusOverride
      )
    ) {
      return;
    }
    if (this._statusTimer !== null) {
      window.clearTimeout(this._statusTimer);
      this._statusTimer = null;
    }
    this._statusOverride = "";
    this._statusOverrideError = false;
  }

  _handleVisibilityChange() {
    if (typeof document === "undefined") return;
    if (document.visibilityState !== "hidden") {
      if (this._config && !this._unlock) this._buildUnlockMachine();
      return;
    }
    if (this._machine) this._machine.notify("visibility-hidden");
    if (this._unlock) this._unlock.dispose();
    this._unlock = null;
    if (this._live) this._stopLive();
    else this._render();
  }

  _unlockEntity() {
    if (this._config.unlock_button) return this._config.unlock_button;
    const siblings = discoverSiblings(this._hass, this._config.camera);
    return siblings.unlockButton || "";
  }

  _isUnlockEntityValid(entityId) {
    if (
      typeof entityId !== "string" ||
      !entityId.startsWith("button.") ||
      !this._hass ||
      !this._hass.states
    ) {
      return false;
    }
    const state = this._hass.states[entityId];
    return !!state && !["unavailable", "unknown"].includes(state.state);
  }

  _snapshotUnlockEntity() {
    const entityId = this._unlockEntity();
    return this._isUnlockEntityValid(entityId) ? entityId : "";
  }

  _ringEntity() {
    if (this._config.ring_sensor) return this._config.ring_sensor;
    const siblings = discoverSiblings(this._hass, this._config.camera);
    return siblings.ringSensor || "";
  }

  // -- audio plumbing ------------------------------------------------------

  _ensureAudioSync() {
    // Must run synchronously inside the press gesture (iOS webview policy).
    const resources = this._audioResources;
    if (!resources || resources.disposed) return;
    if (!resources.audioCtx) {
      const Ctx = window.AudioContext || window.webkitAudioContext;
      if (!Ctx) return;
      try {
        resources.audioCtx = new Ctx({ sampleRate: 8000 });
      } catch (_err) {
        try {
          resources.audioCtx = new Ctx();
        } catch (_err2) {
          resources.audioCtx = null;
          return;
        }
      }
    }
    if (resources.audioCtx.state === "suspended") {
      resources.audioCtx.resume().catch(() => {});
    }
  }

  async _captureStart(resources, onBlock, isCurrent) {
    const valid = () =>
      !resources.disposed &&
      this._audioResources === resources &&
      (typeof isCurrent !== "function" || isCurrent());
    const ctx = resources.audioCtx;
    if (!ctx) throw new Error("audio context unavailable");
    if (ctx.state === "suspended") await ctx.resume();
    if (!valid()) return false;
    if (!resources.workletLoaded) {
      const workletUrl = new URL(
        `./pcm-worklet.js?v=${CARD_VERSION}`,
        import.meta.url
      ).href;
      await ctx.audioWorklet.addModule(workletUrl);
      if (!valid()) return false;
      resources.workletLoaded = true;
    }
    if (!resources.micStream || !valid()) return false;
    const node = new AudioWorkletNode(ctx, "abb-pcm-capture", {
      numberOfInputs: 1,
      numberOfOutputs: 0,
      channelCount: 1,
    });
    node.port.onmessage = (event) => onBlock(event.data);
    const pendingNodes = { node, source: null };
    resources.captureNodes = pendingNodes;
    const source = ctx.createMediaStreamSource(resources.micStream);
    pendingNodes.source = source;
    source.connect(node);
    return true;
  }

  _captureStop(resources) {
    const nodes = resources.captureNodes;
    resources.captureNodes = null;
    if (nodes) {
      try {
        nodes.node.port.postMessage({ cmd: "stop" });
      } catch (_err) {
        /* context may already be gone */
      }
      try {
        nodes.source.disconnect();
      } catch (_err) {
        /* ignore */
      }
      try {
        nodes.node.disconnect();
      } catch (_err) {
        /* ignore */
      }
    }
    if (resources.audioCtx && resources.audioCtx.state !== "closed") {
      try {
        Promise.resolve(resources.audioCtx.suspend()).catch(() => {});
      } catch (_err) {
        /* the context may have closed between the state check and suspend */
      }
    }
  }

  _teardownAudio(resources) {
    resources.disposed = true;
    this._captureStop(resources);
    if (resources.audioCtx) {
      resources.audioCtx.close().catch(() => {});
      resources.audioCtx = null;
      resources.workletLoaded = false;
    }
    if (this._audioResources === resources) this._audioResources = null;
  }

  // -- live view -----------------------------------------------------------

  _sendArmRelease(lease, phase) {
    if (!lease || lease.releasePhases.has(phase)) return;
    lease.releasePhases.add(phase);
    try {
      Promise.resolve(
        lease.hass.callService("abb_welcome", "arm_streaming", {
          ...lease.scope,
          owner_token: lease.ownerToken,
          release: true,
        })
      ).catch(() => {});
    } catch (_err) {
      /* release is best-effort and owner-scoped */
    }
  }

  _requestArmRelease(lease = this._armLease) {
    if (!lease) return;
    lease.releaseRequested = true;
    if (!lease.armSettled) {
      lease.releaseWhilePending = true;
      this._sendArmRelease(lease, "eager");
      return;
    }
    this._sendArmRelease(lease, "settled");
    if (this._armLease === lease) this._armLease = null;
  }

  async _startLive() {
    if (this._live || !this._hass || !this._config) return;
    const generation = ++this._liveGeneration;
    const hass = this._hass;
    const config = { ...this._config };
    const strings = this._strings;
    const ownsLive = () => generation === this._liveGeneration;
    const isCurrent = () => ownsLive() && this._live === "starting";
    this._live = "starting";
    this._render();
    let scope;
    try {
      scope = resolveArmScope(hass, config.camera, config);
      if (!scope) throw new Error(strings.err_missing_scope);
    } catch (err) {
      if (!isCurrent()) return;
      this._stopLive();
      this._flashStatus(mapServiceError(err, strings), true);
      return;
    }
    if (
      typeof RTCPeerConnection === "undefined" ||
      typeof MediaStream === "undefined" ||
      !hass.connection ||
      typeof hass.connection.subscribeMessage !== "function"
    ) {
      this._stopLive();
      this._flashStatus(strings.live_unavailable, true, 10000);
      return;
    }
    const lease = {
      hass,
      scope,
      ownerToken: makeSessionId(),
      armSettled: false,
      releaseRequested: false,
      releaseWhilePending: false,
      releasePhases: new Set(),
    };
    this._armLease = lease;
    let armError = null;
    try {
      await hass.callService("abb_welcome", "arm_streaming", {
        ...scope,
        owner_token: lease.ownerToken,
      });
    } catch (err) {
      armError = err;
    }
    lease.armSettled = true;
    if (lease.releaseRequested) this._requestArmRelease(lease);
    if (armError) {
      this._requestArmRelease(lease);
      if (!isCurrent()) return;
      this._stopLive();
      this._flashStatus(mapServiceError(armError, strings), true);
      return;
    }
    if (!isCurrent()) {
      this._requestArmRelease(lease);
      return;
    }

    this._mountPlayer();
    const session = new WebRtcSession({
      entityId: config.camera,
      callWS: (message) => hass.callWS(message),
      subscribeMessage: (callback, message) =>
        hass.connection.subscribeMessage(callback, message),
      createPeerConnection: (configuration) =>
        new RTCPeerConnection(configuration),
      createMediaStream: () => new MediaStream(),
      onStream: (stream) => {
        if (!ownsLive() || this._webRtc !== session || !this._playerEl) return;
        this._playerEl.srcObject = stream;
        this._playerEl.play().catch(() => {});
      },
      onError: (message) => {
        if (!ownsLive() || this._webRtc !== session) return;
        this._stopLive();
        this._flashStatus(
          `${strings.live_unavailable} ${message}`,
          true,
          10000
        );
      },
    });
    this._webRtc = session;
    const started = await session.start();
    if (!isCurrent() || this._webRtc !== session) return;
    if (!started) {
      this._stopLive();
      return;
    }
    this._live = true;
    const stateObj = hass.states && hass.states[config.camera];
    if (this._machine) {
      this._machine.setReady(
        !!(
          stateObj &&
          stateObj.attributes &&
          stateObj.attributes.talkback_ready === true
        )
      );
    }
    this._render();
  }

  _mountPlayer() {
    this._unmountPlayer();
    const el = document.createElement("video");
    el.controls = true;
    el.autoplay = true;
    el.playsInline = true;
    // Muting the native element permits autoplay but does not affect WebRTC
    // track attachment. The Audio button can therefore recover street audio.
    this._audioUnmuted = false;
    el.muted = true;
    el.addEventListener("volumechange", () => {
      const unmuted = !el.muted && el.volume > 0;
      if (unmuted === this._audioUnmuted) return;
      this._audioUnmuted = unmuted;
      this._render();
    });
    this._refs.media.appendChild(el);
    this._playerEl = el;
  }

  _toggleAudio() {
    this._audioUnmuted = !this._audioUnmuted;
    this._applyAudio();
    this._render();
  }

  _applyAudio() {
    const el = this._playerEl;
    if (!el) return;
    el.muted = !this._audioUnmuted;
    if (this._audioUnmuted) {
      el.volume = 1;
      el.play().catch(() => {});
    }
  }

  _unmountPlayer() {
    const session = this._webRtc;
    this._webRtc = null;
    if (session) session.stop();
    if (this._playerEl) {
      this._playerEl.srcObject = null;
      this._playerEl.remove();
      this._playerEl = null;
    }
  }

  _stopLive() {
    this._liveGeneration++;
    this._requestArmRelease();
    this._unmountPlayer();
    this._live = false;
    if (this._machine) this._machine.setReady(false);
    this._render();
  }

  // -- rendering -----------------------------------------------------------

  _build() {
    if (this._built) return;
    this._built = true;
    const root = this.attachShadow({ mode: "open" });
    root.innerHTML = `
      <style>${CARD_CSS}</style>
      <ha-card>
        <div class="header">
          <span class="name"></span>
          <span class="header-meta">
            <span class="ring-badge hidden" role="status"></span>
            <span class="version-badge"></span>
          </span>
        </div>
        <div class="media">
          <div class="placeholder">
            ${PLACEHOLDER_ICON_SVG}
            <span class="placeholder-text"></span>
          </div>
        </div>
        <div class="status" role="status" aria-live="polite"></div>
        <div class="controls">
          <button class="btn live-btn" type="button"></button>
          <button class="btn icon-btn audio-btn hidden" type="button" aria-pressed="false"></button>
          <button class="btn ptt-btn" type="button" aria-pressed="false"></button>
          <button class="btn unlock-btn" type="button"></button>
          <span class="confirm-wrap hidden">
            <span class="confirm-label"></span>
            <button class="btn confirm-yes" type="button"></button>
            <button class="btn confirm-no" type="button"></button>
          </span>
        </div>
      </ha-card>
    `;
    this._refs = {
      name: root.querySelector(".name"),
      ringBadge: root.querySelector(".ring-badge"),
      versionBadge: root.querySelector(".version-badge"),
      media: root.querySelector(".media"),
      placeholder: root.querySelector(".placeholder"),
      placeholderText: root.querySelector(".placeholder-text"),
      status: root.querySelector(".status"),
      liveBtn: root.querySelector(".live-btn"),
      audioBtn: root.querySelector(".audio-btn"),
      pttBtn: root.querySelector(".ptt-btn"),
      unlockBtn: root.querySelector(".unlock-btn"),
      confirmWrap: root.querySelector(".confirm-wrap"),
      confirmLabel: root.querySelector(".confirm-label"),
      confirmYes: root.querySelector(".confirm-yes"),
      confirmNo: root.querySelector(".confirm-no"),
    };

    this._refs.liveBtn.addEventListener("click", () => {
      if (this._live) this._stopLive();
      else this._startLive();
    });
    this._refs.audioBtn.addEventListener("click", () => this._toggleAudio());

    const ptt = this._refs.pttBtn;
    ptt.addEventListener("pointerdown", (event) => {
      event.preventDefault();
      if (ptt.disabled) return;
      try {
        ptt.setPointerCapture(event.pointerId);
      } catch (_err) {
        /* ignore */
      }
      this._ensureAudioSync();
      this._machine.press();
    });
    ptt.addEventListener("pointerup", () => this._machine.notify("pointerup"));
    ptt.addEventListener("pointercancel", () =>
      this._machine.notify("pointercancel")
    );
    ptt.addEventListener("pointerleave", () =>
      this._machine.notify("pointerleave")
    );
    ptt.addEventListener("contextmenu", (event) => event.preventDefault());
    ptt.addEventListener("keydown", (event) => {
      if ((event.key === " " || event.key === "Enter") && !event.repeat) {
        event.preventDefault();
        if (ptt.disabled) return;
        this._ensureAudioSync();
        this._machine.press();
      }
    });
    ptt.addEventListener("keyup", (event) => {
      if (event.key === " " || event.key === "Enter") {
        this._machine.notify("keyup-space");
      }
    });

    this._refs.unlockBtn.addEventListener("click", () => {
      if (this._unlock) this._unlock.tap();
    });
    this._refs.confirmYes.addEventListener("click", async () => {
      const unlock = this._unlock;
      if (!unlock) return;
      const confirmed = await unlock.confirm();
      if (confirmed && this._unlock === unlock) {
        this._flashStatus(this._strings.unlocked, false);
      }
    });
    this._refs.confirmNo.addEventListener("click", () => {
      if (this._unlock) this._unlock.cancel();
    });
  }

  _flashStatus(text, isError, ms = 6000) {
    this._statusOverride = text;
    this._statusOverrideError = !!isError;
    if (this._statusTimer !== null) window.clearTimeout(this._statusTimer);
    this._statusTimer = window.setTimeout(() => {
      this._statusTimer = null;
      this._statusOverride = "";
      this._statusOverrideError = false;
      this._render();
    }, ms);
    this._render();
  }

  _statusText() {
    const s = this._strings;
    if (this._statusOverride) {
      return { text: this._statusOverride, error: this._statusOverrideError };
    }
    if (this._unlock) {
      if (this._unlock.state === "busy") return { text: s.unlocking, error: false };
      if (this._unlock.state === "error") {
        return { text: `${s.error}: ${this._unlock.errorText}`, error: true };
      }
    }
    if (this._machine) {
      switch (this._machine.state) {
        case "unsupported":
          return {
            text: supportMessage(this._machine.supportReason, s),
            error: false,
          };
        case "mic_denied":
          return { text: s.mic_denied, error: true };
        case "requesting_mic":
          return { text: s.requesting_mic, error: false };
        case "starting":
        case "awaiting_first_pcm":
          return { text: s.connecting, error: false };
        case "talking":
          return { text: s.talking, error: false };
        case "error":
          return {
            text: mapServiceError({ message: this._machine.detail }, s),
            error: true,
          };
        default:
          break;
      }
    }
    if (this._live === "starting") return { text: s.live_starting, error: false };
    if (this._live !== true) return { text: "", error: false };
    if (this._machine && this._machine.state === "blocked") {
      return { text: s.ptt_blocked, error: false };
    }
    return { text: "", error: false };
  }

  _render() {
    if (!this._built || !this._config) return;
    const s = this._strings;
    const refs = this._refs;
    const stateObj =
      this._hass && this._hass.states && this._hass.states[this._config.camera];

    refs.name.textContent =
      this._config.name ||
      (stateObj &&
        (stateObj.attributes.friendly_name || this._config.camera)) ||
      s.name_default;
    refs.versionBadge.textContent = `v${CARD_VERSION}`;
    refs.versionBadge.title = `ABB Welcome Intercom Card v${CARD_VERSION}`;
    refs.versionBadge.setAttribute(
      "aria-label",
      `ABB Welcome Intercom Card version ${CARD_VERSION}`
    );

    // ring badge
    const ringId = this._hass ? this._ringEntity() : "";
    const ringState = ringId && this._hass.states && this._hass.states[ringId];
    const stationId = resolveStationId(
      this._hass,
      this._config.camera,
      this._config
    );
    const ringing = ringMatchesStation(ringState, stationId);
    refs.ringBadge.classList.toggle("hidden", !ringing);
    if (ringing) {
      const station =
        (ringState.attributes &&
          (ringState.attributes.station_name || ringState.attributes.station)) ||
        "";
      refs.ringBadge.textContent = station ? `${s.ringing} · ${station}` : s.ringing;
    }

    // placeholder vs player — idle never shows a stale screenshot, just a
    // neutral placeholder until Live opens the real stream.
    const showPlaceholder = !this._playerEl;
    refs.placeholder.classList.toggle("hidden", !showPlaceholder);
    if (showPlaceholder) {
      refs.placeholderText.textContent = s.idle_placeholder;
    }

    // live button
    refs.liveBtn.textContent = this._live ? s.stop : s.live;
    refs.liveBtn.classList.toggle("active", !!this._live);
    // A slow arm/signaling request must remain cancellable by the user.
    refs.liveBtn.disabled = !this._hass;

    // audio toggle (only meaningful while the player is mounted)
    refs.audioBtn.classList.toggle("hidden", this._live !== true);
    refs.audioBtn.innerHTML = this._audioUnmuted
      ? SPEAKER_ON_SVG
      : SPEAKER_OFF_SVG;
    const audioLabel = this._audioUnmuted ? s.audio_on : s.audio_off;
    refs.audioBtn.setAttribute("aria-label", audioLabel);
    refs.audioBtn.title = audioLabel;
    refs.audioBtn.classList.toggle("active", this._audioUnmuted);
    refs.audioBtn.classList.toggle(
      "attention",
      this._live === true && !this._audioUnmuted
    );
    refs.audioBtn.setAttribute(
      "aria-pressed",
      this._audioUnmuted ? "true" : "false"
    );

    // ptt button
    const machineState = this._machine ? this._machine.state : "blocked";
    const pttEnabled =
      this._live === true &&
      ["idle", "mic_denied", "requesting_mic", "starting", "awaiting_first_pcm", "talking", "error"].includes(
        machineState
      );
    refs.pttBtn.disabled = !pttEnabled;
    refs.pttBtn.textContent =
      machineState === "talking"
        ? s.talking
        : machineState === "awaiting_first_pcm" || machineState === "starting"
          ? s.connecting
          : machineState === "requesting_mic"
            ? s.requesting_mic
            : s.ptt;
    refs.pttBtn.classList.toggle("talking", machineState === "talking");
    refs.pttBtn.classList.toggle(
      "connecting",
      machineState === "starting" || machineState === "awaiting_first_pcm"
    );
    refs.pttBtn.setAttribute(
      "aria-pressed",
      machineState === "talking" ? "true" : "false"
    );
    refs.pttBtn.setAttribute("aria-label", s.ptt);

    // unlock
    const unlockEntity = this._hass ? this._unlockEntity() : "";
    const unlockAvailable = this._isUnlockEntityValid(unlockEntity);
    const unlockState = this._unlock ? this._unlock.state : "idle";
    refs.unlockBtn.textContent = s.unlock;
    refs.unlockBtn.disabled =
      !unlockAvailable || !this._unlock || unlockState === "busy";
    refs.unlockBtn.classList.toggle(
      "hidden",
      unlockState === "confirm" || !unlockAvailable
    );
    refs.confirmWrap.classList.toggle("hidden", unlockState !== "confirm");
    refs.confirmLabel.textContent = s.unlock_confirm;
    refs.confirmYes.textContent = s.confirm;
    refs.confirmNo.textContent = s.cancel;

    // status line
    const status = this._statusText();
    refs.status.textContent = status.text;
    refs.status.classList.toggle("error", status.error);
  }
}

// ---------------------------------------------------------------------------
// Registration (browser only)
// ---------------------------------------------------------------------------

if (typeof window !== "undefined" && typeof customElements !== "undefined") {
  if (!customElements.get(CARD_TAG)) {
    customElements.define("abb-welcome-intercom-card", AbbWelcomeIntercomCard);
  }
  window.customCards = window.customCards || [];
  if (!window.customCards.some((card) => card.type === CARD_TAG)) {
    window.customCards.push({
      type: CARD_TAG,
      name: "ABB Welcome Intercom",
      description:
        "Doorbell camera with live audio/video, hold-to-talk and confirmed unlock.",
      preview: false,
      documentationURL: "https://github.com/rankjie/ha-abb-welcome",
      getEntitySuggestion: (hass, entityId) => {
        try {
          return entitySuggestion(hass, entityId);
        } catch (_err) {
          return null;
        }
      },
    });
  }
  // eslint-disable-next-line no-console
  console.info(
    `%c ABB-WELCOME-INTERCOM-CARD %c v${CARD_VERSION}`,
    "background:#1c4587;color:#fff;padding:2px 6px;border-radius:3px",
    ""
  );
}

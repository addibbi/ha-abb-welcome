/* Minimal DOM smoke test for the actual custom element (zero dependencies). */

import { test } from "node:test";
import assert from "node:assert/strict";

class FakeClassList {
  constructor() {
    this.values = new Set();
  }
  toggle(name, force) {
    const add = force === undefined ? !this.values.has(name) : force;
    if (add) this.values.add(name);
    else this.values.delete(name);
    return add;
  }
  contains(name) {
    return this.values.has(name);
  }
}

class FakeNode {
  constructor() {
    this.classList = new FakeClassList();
    this.listeners = new Map();
    this.attributes = new Map();
    this.children = [];
    this.disabled = false;
    this.textContent = "";
    this.innerHTML = "";
  }
  addEventListener(name, callback) {
    this.listeners.set(name, callback);
  }
  appendChild(child) {
    this.children.push(child);
    child.parent = this;
  }
  setAttribute(name, value) {
    this.attributes.set(name, String(value));
  }
  setPointerCapture() {}
  remove() {
    this.removed = true;
  }
}

class FakeVideo extends FakeNode {
  constructor() {
    super();
    this.muted = false;
    this.playCalls = 0;
    this.srcObject = null;
  }
  play() {
    this.playCalls++;
    return Promise.resolve();
  }
}

class FakeRoot extends FakeNode {
  constructor() {
    super();
    this.nodes = new Map(
      [
        ".name",
        ".ring-badge",
        ".version-badge",
        ".media",
        ".placeholder",
        ".placeholder-text",
        ".status",
        ".live-btn",
        ".audio-btn",
        ".ptt-btn",
        ".unlock-btn",
        ".confirm-wrap",
        ".confirm-label",
        ".confirm-yes",
        ".confirm-no",
      ].map((selector) => [selector, new FakeNode()])
    );
  }
  querySelector(selector) {
    return this.nodes.get(selector) || null;
  }
}

class FakeHTMLElement {
  attachShadow() {
    this.shadowRoot = new FakeRoot();
    return this.shadowRoot;
  }
}

test("native video unmute and mic-denied retry work through the real card", async () => {
  const registry = new Map();
  const documentListeners = new Map();
  const micTracks = [];
  const serviceCalls = [];
  class FakeAudioContext {
    constructor() {
      this.state = "running";
      this.audioWorklet = { addModule: async () => {} };
    }
    resume() {
      this.state = "running";
      return Promise.resolve();
    }
    suspend() {
      this.state = "suspended";
      return Promise.resolve();
    }
    close() {
      this.state = "closed";
      return Promise.resolve();
    }
    createMediaStreamSource() {
      return { connect() {}, disconnect() {} };
    }
  }
  class FakeAudioWorkletNode {
    constructor() {
      this.port = { onmessage: null, postMessage() {} };
    }
    disconnect() {}
  }
  globalThis.HTMLElement = FakeHTMLElement;
  globalThis.customElements = {
    get: (name) => registry.get(name),
    define: (name, constructor) => registry.set(name, constructor),
  };
  globalThis.window = {
    customCards: [],
    isSecureContext: true,
    AudioContext: FakeAudioContext,
    addEventListener: () => {},
    removeEventListener: () => {},
    setTimeout,
    clearTimeout,
  };
  globalThis.AudioContext = FakeAudioContext;
  globalThis.AudioWorkletNode = FakeAudioWorkletNode;
  globalThis.document = {
    visibilityState: "visible",
    addEventListener: (name, callback) =>
      documentListeners.set(name, callback),
    removeEventListener: (name) => documentListeners.delete(name),
    createElement: (tag) => {
      assert.equal(tag, "video");
      return new FakeVideo();
    },
  };
  Object.defineProperty(globalThis, "navigator", {
    configurable: true,
    value: {
      mediaDevices: {
        getUserMedia: async () => {
          const track = {
            readyState: "live",
            stops: 0,
            stop() {
              this.stops++;
              this.readyState = "ended";
            },
          };
          micTracks.push(track);
          return { getTracks: () => [track] };
        },
      },
    },
  });

  const module = await import(
    "../../custom_components/abb_welcome/frontend/abb-welcome-intercom-card.js?dom-smoke"
  );
  const Card = registry.get("abb-welcome-intercom-card");
  const card = new Card();
  card.setConfig({ camera: "camera.door", unlock_button: "button.unlock" });
  card.hass = {
    connected: true,
    connection: { connected: true },
    states: {
      "camera.door": {
        state: "idle",
        attributes: { friendly_name: "Door", talkback_ready: true },
      },
      "button.unlock": { state: "idle", attributes: {} },
    },
    entities: {
      "camera.door": { device_id: "gateway", platform: "abb_welcome" },
    },
    devices: { gateway: { primary_config_entry: "entry" } },
    callService: async (domain, service, data) => {
      serviceCalls.push({ domain, service, data });
    },
  };
  card.connectedCallback();
  card._mountPlayer();
  card._live = "starting";
  card._render();
  const headerMarkup =
    card.shadowRoot.innerHTML.match(
      /<div class="header">([\s\S]*?)<\/div>/
    )?.[1] || "";
  assert.match(headerMarkup, /class="version-badge"/);
  assert.equal(card._refs.versionBadge.textContent, `v${module.CARD_VERSION}`);
  assert.equal(
    card._refs.versionBadge.title,
    `ABB Welcome Intercom Card v${module.CARD_VERSION}`
  );
  assert.equal(
    card._refs.versionBadge.attributes.get("aria-label"),
    `ABB Welcome Intercom Card version ${module.CARD_VERSION}`
  );
  assert.equal(card._refs.liveBtn.textContent, "Stop");
  assert.equal(card._refs.liveBtn.disabled, false);

  card._live = true;
  card._machine.state = "mic_denied";
  card._render();

  assert.equal(card._playerEl.muted, true);
  assert.equal(card._refs.pttBtn.disabled, false);
  card._playerEl.muted = false;
  card._playerEl.volume = 1;
  card._playerEl.listeners.get("volumechange")();
  assert.equal(card._audioUnmuted, true);
  card._playerEl.muted = true;
  card._playerEl.listeners.get("volumechange")();
  assert.equal(card._audioUnmuted, false);
  card._toggleAudio();
  assert.equal(card._playerEl.muted, false);
  assert.equal(card._playerEl.playCalls, 1);
  assert.equal(card._refs.audioBtn.classList.contains("active"), true);
  assert.equal(card._refs.audioBtn.attributes.get("aria-pressed"), "true");

  globalThis.document.visibilityState = "hidden";
  documentListeners.get("visibilitychange")();
  assert.equal(card._live, false);
  assert.equal(card._playerEl, null);
  documentListeners.get("visibilitychange")();
  assert.equal(card._playerEl, null);

  card._flashStatus("stale status", true);
  assert.equal(card._statusOverride, "stale status");

  const unlockBeforeDisconnect = card._unlock;
  card.disconnectedCallback();
  assert.equal(card._playerEl, null);
  assert.equal(card._unlock, null);
  assert.equal(card._statusOverride, "");
  assert.equal(card._statusOverrideError, false);

  globalThis.document.visibilityState = "visible";
  card.connectedCallback();
  const machineAfterReconnect = card._machine;
  assert.ok(card._unlock);
  assert.notEqual(card._unlock, unlockBeforeDisconnect);
  card._unlock.tap();
  assert.equal(card._unlock.state, "confirm");
  card._unlock.cancel();
  assert.equal(card._statusOverride, "");

  card._live = true;
  card.hass = card.hass;
  card._render();
  assert.equal(card._refs.pttBtn.disabled, false);
  card._refs.pttBtn.listeners.get("pointerdown")({
    pointerId: 1,
    preventDefault() {},
  });
  for (let i = 0; i < 8; i++) await Promise.resolve();
  assert.equal(card._machine, machineAfterReconnect);
  assert.equal(card._machine.state, "awaiting_first_pcm");
  assert.equal(micTracks.at(-1).stops, 0);
  card._refs.pttBtn.listeners.get("pointerup")();
  assert.equal(micTracks.at(-1).stops, 1);
  assert.deepEqual(
    serviceCalls.slice(-2).map(({ service }) => service),
    ["talk_start", "talk_stop"]
  );
  card.disconnectedCallback();
});

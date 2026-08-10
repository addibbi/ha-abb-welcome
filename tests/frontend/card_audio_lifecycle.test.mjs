/* Card-level privacy/resource tests for the real audio adapters. */

import { test } from "node:test";
import assert from "node:assert/strict";

import { AbbWelcomeIntercomCard } from "../../custom_components/abb_welcome/frontend/abb-welcome-intercom-card.js";
import { deferred, settle } from "./_harness.mjs";

function makeTrack(name) {
  return {
    name,
    readyState: "live",
    stops: 0,
    stop() {
      this.stops++;
      this.readyState = "ended";
    },
  };
}

function makeStream(track) {
  return { getTracks: () => [track] };
}

function installAudioBrowser({
  getUserMedia,
  addModule,
  makeWorklet,
  makeSource,
  initialState = "running",
  resume,
} = {}) {
  let nextTimer = 0;
  const timers = new Map();
  const contexts = [];
  const nodes = [];

  class FakeAudioContext {
    constructor() {
      this.state = initialState;
      this.resumeCalls = 0;
      this.suspendCalls = 0;
      this.closeCalls = 0;
      this._operation = Promise.resolve();
      this.audioWorklet = {
        addModule: async (url) => {
          if (addModule) return addModule(url);
          return undefined;
        },
      };
      contexts.push(this);
    }

    resume() {
      this.resumeCalls++;
      const operation = this._operation
        .catch(() => {})
        .then(() => (resume ? resume() : undefined))
        .then(() => {
          this.state = "running";
        });
      this._operation = operation;
      return operation;
    }

    suspend() {
      this.suspendCalls++;
      const operation = this._operation.catch(() => {}).then(() => {
        this.state = "suspended";
      });
      this._operation = operation;
      return operation;
    }

    close() {
      this.closeCalls++;
      this.state = "closed";
      return Promise.resolve();
    }

    createMediaStreamSource(stream) {
      if (makeSource) return makeSource(stream);
      return {
        stream,
        connected: null,
        disconnectCalls: 0,
        connect(node) {
          this.connected = node;
        },
        disconnect() {
          this.disconnectCalls++;
          this.connected = null;
        },
      };
    }
  }

  class FakeAudioWorkletNode {
    constructor(context, processor) {
      if (makeWorklet) {
        const replacement = makeWorklet(context, processor);
        if (replacement) return replacement;
      }
      this.context = context;
      this.processor = processor;
      this.disconnectCalls = 0;
      this.port = {
        onmessage: null,
        messages: [],
        postMessage: (message) => this.port.messages.push(message),
      };
      nodes.push(this);
    }

    disconnect() {
      this.disconnectCalls++;
    }
  }

  globalThis.window = {
    isSecureContext: true,
    AudioContext: FakeAudioContext,
    setTimeout: (fn, ms) => {
      const id = ++nextTimer;
      timers.set(id, { fn, ms });
      return id;
    },
    clearTimeout: (id) => timers.delete(id),
  };
  globalThis.AudioContext = FakeAudioContext;
  globalThis.AudioWorkletNode = FakeAudioWorkletNode;
  Object.defineProperty(globalThis, "navigator", {
    configurable: true,
    value: {
      mediaDevices: {
        getUserMedia: getUserMedia || (() => Promise.reject(new Error("unused"))),
      },
    },
  });
  return { contexts, nodes, timers };
}

function makeHass(calls) {
  return {
    connected: true,
    connection: { connected: true },
    states: {
      "camera.front": {
        state: "idle",
        attributes: { talkback_ready: true },
      },
      "camera.back": {
        state: "idle",
        attributes: { talkback_ready: true },
      },
    },
    entities: {
      "camera.front": { device_id: "gateway", platform: "abb_welcome" },
      "camera.back": { device_id: "gateway", platform: "abb_welcome" },
    },
    devices: { gateway: { primary_config_entry: "entry" } },
    callService: (domain, service, data) => {
      calls.push({ domain, service, data });
      return Promise.resolve();
    },
  };
}

function makeReadyCard(hass, camera = "camera.front") {
  const card = new AbbWelcomeIntercomCard();
  card.setConfig({ camera });
  card.hass = hass;
  card._live = true;
  card.hass = hass;
  assert.equal(card._machine.state, "idle");
  return card;
}

test("release during getUserMedia suspends audio and a new hold owns a fresh stream", async () => {
  const firstMic = deferred();
  const firstTrack = makeTrack("first");
  const secondTrack = makeTrack("second");
  let acquireCount = 0;
  const browser = installAudioBrowser({
    getUserMedia: () => {
      acquireCount++;
      return acquireCount === 1
        ? firstMic.promise
        : Promise.resolve(makeStream(secondTrack));
    },
  });
  const calls = [];
  const hass = makeHass(calls);
  const card = makeReadyCard(hass);

  card._ensureAudioSync();
  const firstPress = card._machine.press();
  await settle();
  assert.equal(card._machine.state, "requesting_mic");
  assert.equal(browser.contexts[0].state, "running");
  card._machine.notify("pointercancel");
  assert.equal(card._machine.state, "idle");
  await settle();
  assert.equal(browser.contexts[0].state, "suspended");

  card._ensureAudioSync();
  const secondPress = card._machine.press();
  await secondPress;
  assert.equal(card._machine.state, "awaiting_first_pcm");
  assert.equal(card._audioResources.micStream.getTracks()[0], secondTrack);
  assert.equal(secondTrack.stops, 0);

  firstMic.resolve(makeStream(firstTrack));
  await firstPress;
  assert.equal(firstTrack.stops, 1);
  assert.equal(secondTrack.stops, 0);
  assert.equal(card._machine.state, "awaiting_first_pcm");
  assert.deepEqual(calls.map(({ service }) => service), ["talk_start"]);

  card._machine.notify("pointerup");
  assert.equal(secondTrack.stops, 1);
  await settle();
  assert.equal(browser.contexts[0].state, "suspended");
  assert.deepEqual(calls.map(({ service }) => service), [
    "talk_start",
    "talk_stop",
  ]);
  assert.equal(
    [...browser.timers.values()].some(({ ms }) => ms === 60000),
    false
  );
});

test("microphone denial leaves no running audio context", async () => {
  const denied = new Error("permission denied");
  denied.name = "NotAllowedError";
  const browser = installAudioBrowser({
    getUserMedia: () => Promise.reject(denied),
  });
  const calls = [];
  const card = makeReadyCard(makeHass(calls));

  card._ensureAudioSync();
  await card._machine.press();
  await settle();
  assert.equal(card._machine.state, "mic_denied");
  assert.equal(card._audioResources.micStream, null);
  assert.equal(browser.contexts[0].state, "suspended");
  assert.deepEqual(calls, []);
});

test("release queues suspend behind an in-flight AudioContext resume", async () => {
  const resumeGate = deferred();
  const micGate = deferred();
  const track = makeTrack("late-mic");
  const browser = installAudioBrowser({
    initialState: "suspended",
    resume: () => resumeGate.promise,
    getUserMedia: () => micGate.promise,
  });
  const calls = [];
  const card = makeReadyCard(makeHass(calls));

  card._ensureAudioSync();
  const press = card._machine.press();
  await settle();
  card._machine.notify("pointerup");
  assert.equal(browser.contexts[0].suspendCalls, 1);
  resumeGate.resolve();
  await settle();
  assert.equal(browser.contexts[0].state, "suspended");

  micGate.resolve(makeStream(track));
  await press;
  assert.equal(track.stops, 1);
  assert.equal(browser.contexts[0].state, "suspended");
  assert.deepEqual(calls, []);
});

for (const failure of ["addModule", "worklet-constructor", "source-connect"]) {
  test(`${failure} failure releases the track and suspends audio`, async () => {
    const track = makeTrack(failure);
    const browser = installAudioBrowser({
      getUserMedia: () => Promise.resolve(makeStream(track)),
      addModule:
        failure === "addModule"
          ? () => Promise.reject(new Error("worklet load failed"))
          : undefined,
      makeWorklet:
        failure === "worklet-constructor"
          ? () => {
              throw new Error("capture node failed");
            }
          : undefined,
      makeSource:
        failure === "source-connect"
          ? () => ({
              connect() {
                throw new Error("capture connect failed");
              },
              disconnect() {},
            })
          : undefined,
    });
    const calls = [];
    const card = makeReadyCard(makeHass(calls));

    card._ensureAudioSync();
    await card._machine.press();
    await settle();
    assert.equal(card._machine.state, "error");
    assert.equal(track.stops, 1);
    assert.equal(card._audioResources.micStream, null);
    assert.equal(browser.contexts[0].state, "suspended");
    assert.deepEqual(calls, []);
  });
}

test("late capture setup from an old hold cannot stop the next hold", async () => {
  const firstModule = deferred();
  const tracks = [makeTrack("first"), makeTrack("second")];
  let moduleCount = 0;
  const browser = installAudioBrowser({
    getUserMedia: () => Promise.resolve(makeStream(tracks.shift())),
    addModule: () => {
      moduleCount++;
      return moduleCount === 1 ? firstModule.promise : Promise.resolve();
    },
  });
  const calls = [];
  const card = makeReadyCard(makeHass(calls));

  card._ensureAudioSync();
  const firstPress = card._machine.press();
  await settle();
  const firstTrack = card._audioResources.micStream.getTracks()[0];
  assert.equal(card._machine.state, "starting");
  card._machine.notify("pointerup");
  assert.equal(firstTrack.stops, 1);
  assert.equal(card._machine.state, "idle");
  assert.deepEqual(calls, []);

  card._ensureAudioSync();
  const secondPress = card._machine.press();
  await secondPress;
  const secondTrack = card._audioResources.micStream.getTracks()[0];
  const secondNodes = card._audioResources.captureNodes;
  assert.equal(card._machine.state, "awaiting_first_pcm");
  assert.equal(secondTrack.stops, 0);

  firstModule.resolve();
  await firstPress;
  assert.equal(card._machine.state, "awaiting_first_pcm");
  assert.equal(card._audioResources.captureNodes, secondNodes);
  assert.equal(secondTrack.stops, 0);
  assert.equal(browser.contexts[0].state, "running");
  card._machine.notify("pointerup");
  assert.equal(secondTrack.stops, 1);
});

for (const disconnect of ["connected-false", "null"]) {
  test(`${disconnect} reconnect rebuilds talkback resources and permits a new hold`, async () => {
    const tracks = [];
    installAudioBrowser({
      getUserMedia: () => {
        const track = makeTrack(`track-${tracks.length + 1}`);
        tracks.push(track);
        return Promise.resolve(makeStream(track));
      },
    });
    const calls = [];
    const hass = makeHass(calls);
    const card = makeReadyCard(hass);
    const oldMachine = card._machine;

    card._ensureAudioSync();
    await oldMachine.press();
    assert.equal(oldMachine.state, "awaiting_first_pcm");
    if (disconnect === "null") {
      card.hass = null;
    } else {
      card.hass = {
        ...hass,
        connected: false,
        connection: { connected: false },
      };
    }
    assert.equal(tracks[0].stops, 1);
    assert.equal(card._machine, null);

    card.hass = hass;
    assert.ok(card._machine);
    assert.notEqual(card._machine, oldMachine);
    card._live = true;
    card.hass = hass;
    card._ensureAudioSync();
    await card._machine.press();
    assert.equal(card._machine.state, "awaiting_first_pcm");
    assert.equal(tracks[1].stops, 0);
    card._machine.notify("pointerup");
    assert.equal(tracks[1].stops, 1);
    assert.equal(
      calls.filter(({ service }) => service === "talk_start").length,
      2
    );
    assert.equal(
      calls.filter(({ service }) => service === "talk_stop").length,
      2
    );
  });
}

test("config replacement isolates a pending microphone grant from the new hold", async () => {
  const oldMic = deferred();
  const oldTrack = makeTrack("old-config");
  const newTrack = makeTrack("new-config");
  let acquireCount = 0;
  installAudioBrowser({
    getUserMedia: () => {
      acquireCount++;
      return acquireCount === 1
        ? oldMic.promise
        : Promise.resolve(makeStream(newTrack));
    },
  });
  const calls = [];
  const hass = makeHass(calls);
  const card = makeReadyCard(hass);
  const oldMachine = card._machine;

  card._ensureAudioSync();
  const oldPress = oldMachine.press();
  await settle();
  card.setConfig({ camera: "camera.back" });
  card._live = true;
  card.hass = hass;
  card._ensureAudioSync();
  await card._machine.press();
  assert.equal(card._machine.state, "awaiting_first_pcm");
  assert.equal(newTrack.stops, 0);

  oldMic.resolve(makeStream(oldTrack));
  await oldPress;
  assert.equal(oldTrack.stops, 1);
  assert.equal(newTrack.stops, 0);
  assert.equal(card._machine.state, "awaiting_first_pcm");
  card._machine.notify("pointerup");
  assert.equal(newTrack.stops, 1);
});

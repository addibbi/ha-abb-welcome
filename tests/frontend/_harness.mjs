/*
 * Shared fakes for the TalkbackMachine tests: deferred service calls,
 * counting mic/capture ports, and injected timers. No DOM involved.
 */

import { TalkbackMachine } from "../../custom_components/abb_welcome/frontend/abb-welcome-intercom-card.js";

export function deferred() {
  const d = {};
  d.promise = new Promise((resolve, reject) => {
    d.resolve = resolve;
    d.reject = reject;
  });
  return d;
}

export function makeHarness(overrides = {}) {
  const h = {
    calls: [],
    states: [],
    micGranted: overrides.micGranted ?? false,
    micAcquires: 0,
    micReleases: 0,
    lateMicReleases: 0,
    captureStarts: 0,
    captureStops: 0,
    lateCaptureStops: 0,
    teardowns: 0,
    timers: [],
    onBlock: null,
    micAcquireImpl: overrides.micAcquireImpl || null,
    captureStartImpl: overrides.captureStartImpl || null,
  };
  let timerId = 0;
  let uuidN = 0;
  h.ports = {
    entityId: "camera.abb_door",
    callService: (service, data) => {
      const d = deferred();
      h.calls.push({ service, data, d });
      return d.promise;
    },
    mic: {
      granted: () => h.micGranted,
      acquire: async (isCurrent) => {
        h.micAcquires++;
        if (h.micAcquireImpl) {
          await h.micAcquireImpl();
        }
        if (typeof isCurrent === "function" && !isCurrent()) {
          h.lateMicReleases++;
          h.micReleases++;
          h.micGranted = false;
          return false;
        }
        h.micGranted = true;
        return true;
      },
      release: () => {
        if (!h.micGranted) return;
        h.micReleases++;
        h.micGranted = false;
      },
    },
    capture: {
      start: async (onBlock, isCurrent) => {
        h.captureStarts++;
        if (h.captureStartImpl) await h.captureStartImpl();
        if (typeof isCurrent === "function" && !isCurrent()) {
          h.lateCaptureStops++;
          return false;
        }
        h.onBlock = onBlock;
        return true;
      },
      stop: () => {
        h.captureStops++;
        h.onBlock = null;
      },
    },
    teardownAudio: () => {
      h.teardowns++;
    },
    uuid: () => `uuid-${++uuidN}`,
    setTimeout: (fn, ms) => {
      const id = ++timerId;
      h.timers.push({ id, fn, ms });
      return id;
    },
    clearTimeout: (id) => {
      h.timers = h.timers.filter((t) => t.id !== id);
    },
    onState: (state, detail) => h.states.push({ state, detail }),
  };
  return h;
}

export function callsFor(h, service) {
  return h.calls.filter((c) => c.service === service);
}

export async function settle(rounds = 6) {
  for (let i = 0; i < rounds; i++) await Promise.resolve();
}

export function makeMachine(h) {
  const machine = new TalkbackMachine(h.ports);
  machine.setSupport({ ok: true, reason: null });
  return machine;
}

/** Drive a fresh machine through press → talk_start → first accepted chunk. */
export async function driveToTalking(h, machine) {
  machine.setReady(true);
  const pressPromise = machine.press();
  await settle();
  const [start] = callsFor(h, "talk_start");
  start.d.resolve();
  await pressPromise;
  h.onBlock(new Int16Array(1024));
  const [pcm] = callsFor(h, "talk_pcm16le");
  pcm.d.resolve();
  await settle();
  if (machine.state !== "talking") {
    throw new Error(`expected talking, got ${machine.state}`);
  }
  return { pressPromise };
}

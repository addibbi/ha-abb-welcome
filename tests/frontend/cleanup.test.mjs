/*
 * Cleanup matrix: every release/cancel/focus/visibility/disconnect event,
 * fired while talking, produces exactly one talk_stop and one capture stop;
 * every terminal path releases the microphone immediately; hard events also
 * tear down the audio context. Double-fired events stay idempotent.
 */

import { test } from "node:test";
import assert from "node:assert/strict";

import {
  makeHarness,
  makeMachine,
  callsFor,
  settle,
  deferred,
  driveToTalking,
} from "./_harness.mjs";

const SOFT_EVENTS = [
  "pointerup",
  "pointercancel",
  "pointerleave",
  "keyup-space",
  "window-blur",
  "visibility-hidden",
];
const HARD_EVENTS = ["disconnected", "config-changed", "hass-disconnected"];

for (const event of SOFT_EVENTS) {
  test(`${event} while talking: one stop, capture halted, mic released`, async () => {
    const h = makeHarness();
    const machine = makeMachine(h);
    await driveToTalking(h, machine);

    machine.notify(event);
    assert.equal(callsFor(h, "talk_stop").length, 1);
    assert.equal(h.captureStops, 1);
    assert.equal(h.micReleases, 1);
    assert.equal(h.micGranted, false);
    assert.equal(h.teardowns, 0);
    assert.equal(machine.state, "idle");
  });
}

for (const event of HARD_EVENTS) {
  test(`${event} while talking: stop + mic release + audio teardown`, async () => {
    const h = makeHarness();
    const machine = makeMachine(h);
    await driveToTalking(h, machine);

    machine.notify(event);
    assert.equal(callsFor(h, "talk_stop").length, 1);
    assert.equal(h.captureStops, 1);
    assert.equal(h.micReleases, 1);
    assert.equal(h.teardowns, 1);
  });
}

test("talkback_ready flipping false mid-hold stops the hold", async () => {
  const h = makeHarness();
  const machine = makeMachine(h);
  await driveToTalking(h, machine);

  machine.setReady(false); // stream tore down underneath us
  assert.equal(callsFor(h, "talk_stop").length, 1);
  assert.equal(h.captureStops, 1);
  assert.equal(h.micReleases, 1);
  assert.equal(machine.state, "blocked");
});

test("double fire (pointerup then window-blur) stays idempotent", async () => {
  const h = makeHarness();
  const machine = makeMachine(h);
  await driveToTalking(h, machine);

  machine.notify("pointerup");
  machine.notify("window-blur");
  machine.notify("visibility-hidden");
  assert.equal(callsFor(h, "talk_stop").length, 1);
  assert.equal(h.captureStops, 1);
  assert.equal(h.micReleases, 1);
});

test("hard event when idle still tears down audio and mic", async () => {
  const h = makeHarness();
  const machine = makeMachine(h);
  await driveToTalking(h, machine);
  machine.notify("pointerup");
  assert.equal(callsFor(h, "talk_stop").length, 1);

  machine.notify("disconnected");
  assert.equal(callsFor(h, "talk_stop").length, 1); // no second stop
  assert.equal(h.micReleases, 1);
  assert.equal(h.teardowns, 1);
});

test("blocks arriving after the stop are ignored", async () => {
  const h = makeHarness();
  const machine = makeMachine(h);
  await driveToTalking(h, machine);
  const blockSink = h.onBlock; // captured before stop clears it
  machine.notify("pointerup");
  const afterStop = callsFor(h, "talk_pcm16le").length;
  blockSink(new Int16Array(2048)); // stale worklet message after release
  await settle();
  assert.equal(callsFor(h, "talk_pcm16le").length, afterStop);
});

test("release has no microphone warm-cache timer", async () => {
  const h = makeHarness();
  const machine = makeMachine(h);
  await driveToTalking(h, machine);
  machine.notify("pointerup");

  assert.equal(h.micReleases, 1);
  assert.equal(h.micGranted, false);
  assert.equal(h.timers.some((timer) => timer.ms === 60000), false);
});

for (const event of [...SOFT_EVENTS, ...HARD_EVENTS]) {
  test(`${event}: late microphone grant is stopped without side effects`, async () => {
    const acquireGate = deferred();
    const h = makeHarness({ micAcquireImpl: () => acquireGate.promise });
    const machine = makeMachine(h);
    machine.setReady(true);
    const pending = machine.press();
    await settle();
    assert.equal(machine.state, "requesting_mic");

    machine.notify(event);
    const statesAfterEvent = h.states.length;
    acquireGate.resolve();
    await pending;
    assert.equal(h.micGranted, false);
    assert.equal(h.lateMicReleases, 1);
    assert.equal(h.captureStarts, 0);
    assert.equal(h.calls.length, 0);
    assert.equal(h.timers.some((timer) => timer.ms === 60000), false);
    assert.equal(h.states.length, statesAfterEvent);
  });
}

for (const event of ["pointerup", ...HARD_EVENTS]) {
  test(`${event}: late capture start is discarded without ABB calls`, async () => {
    const captureGate = deferred();
    const h = makeHarness({
      micGranted: true,
      captureStartImpl: () => captureGate.promise,
    });
    const machine = makeMachine(h);
    machine.setReady(true);
    const pending = machine.press();
    await settle();
    assert.equal(machine.state, "starting");

    machine.notify(event);
    const statesAfterEvent = h.states.length;
    assert.equal(h.micGranted, false);
    assert.equal(h.calls.length, 0);
    captureGate.resolve();
    await pending;
    assert.equal(h.lateCaptureStops, 1);
    assert.equal(h.calls.length, 0);
    assert.equal(h.timers.some((timer) => timer.ms === 60000), false);
    assert.equal(h.states.length, statesAfterEvent);
  });
}

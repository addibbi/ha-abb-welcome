/*
 * TalkbackMachine invariants: strict start → pcm → stop ordering with one
 * session id targeted at one camera entity; "talking" appears only after the
 * first PCM chunk is accepted; releases during the permission prompt or the
 * in-flight talk_start never leave a live session behind; repeated service
 * failures abort with a best-effort stop; the send window is bounded with
 * drop-oldest overflow; each hold gets a fresh session id.
 */

import { test } from "node:test";
import assert from "node:assert/strict";

import {
  MAX_IN_FLIGHT,
  MAX_BACKLOG,
} from "../../custom_components/abb_welcome/frontend/abb-welcome-intercom-card.js";
import {
  makeHarness,
  makeMachine,
  callsFor,
  settle,
  deferred,
  driveToTalking,
} from "./_harness.mjs";

test("start → pcm → stop, one session id, explicit entity target", async () => {
  const h = makeHarness();
  const machine = makeMachine(h);
  machine.setReady(true);

  const pressPromise = machine.press();
  await settle();
  const starts = callsFor(h, "talk_start");
  assert.equal(starts.length, 1);
  assert.equal(starts[0].data.entity_id, "camera.abb_door");
  assert.equal(starts[0].data.talkback_session_id, "uuid-1");
  starts[0].d.resolve();
  await pressPromise;
  assert.equal(machine.state, "awaiting_first_pcm");

  h.onBlock(new Int16Array(1024));
  const pcm = callsFor(h, "talk_pcm16le");
  assert.equal(pcm.length, 1);
  assert.equal(pcm[0].data.entity_id, "camera.abb_door");
  assert.equal(pcm[0].data.talkback_session_id, "uuid-1");
  assert.ok(pcm[0].data.pcm16le.length > 0);
  assert.equal(machine.state, "awaiting_first_pcm"); // not talking yet
  pcm[0].d.resolve();
  await settle();
  assert.equal(machine.state, "talking");

  machine.notify("pointerup");
  const stops = callsFor(h, "talk_stop");
  assert.equal(stops.length, 1);
  assert.equal(stops[0].data.talkback_session_id, "uuid-1");
  assert.equal(machine.state, "idle");
});

test("pcm rejection before any success never shows talking", async () => {
  const h = makeHarness();
  const machine = makeMachine(h);
  machine.setReady(true);
  const pressPromise = machine.press();
  await settle();
  callsFor(h, "talk_start")[0].d.resolve();
  await pressPromise;
  h.onBlock(new Int16Array(1024));
  const [pcm] = callsFor(h, "talk_pcm16le");
  pcm.d.reject(new Error("boom"));
  await settle();
  assert.notEqual(machine.state, "talking");
});

test("release during the mic prompt sends zero service calls", async () => {
  const acquireGate = deferred();
  const h = makeHarness({ micAcquireImpl: () => acquireGate.promise });
  const machine = makeMachine(h);
  machine.setReady(true);

  const pressPromise = machine.press();
  await settle();
  assert.equal(machine.state, "requesting_mic");
  machine.notify("pointerup");
  assert.equal(machine.state, "idle");
  acquireGate.resolve(); // permission granted after the finger lifted
  await pressPromise;
  assert.equal(h.calls.length, 0);
  assert.equal(h.captureStarts, 0);
});

test("release while talk_start is in flight sends a compensating stop", async () => {
  const h = makeHarness({ micGranted: true });
  const machine = makeMachine(h);
  machine.setReady(true);

  const pressPromise = machine.press();
  await settle();
  const [start] = callsFor(h, "talk_start");
  machine.notify("pointerup");
  assert.equal(callsFor(h, "talk_stop").length, 1); // eager owner-scoped stop
  assert.equal(h.micGranted, false);
  start.d.resolve();
  await pressPromise;
  assert.equal(callsFor(h, "talk_stop").length, 2); // post-start compensation
  assert.equal(machine.state, "idle");
  assert.equal(h.captureStops, 1);
});

test("late talk_start from hold one cannot tear down hold two", async () => {
  const h = makeHarness({ micGranted: true });
  const machine = makeMachine(h);
  machine.setReady(true);

  const firstPress = machine.press();
  await settle();
  const firstStart = callsFor(h, "talk_start")[0];
  machine.notify("pointerup");
  assert.equal(machine.state, "idle");
  assert.equal(callsFor(h, "talk_stop").length, 1);

  const secondPress = machine.press();
  await settle();
  const secondStart = callsFor(h, "talk_start")[1];
  secondStart.d.resolve();
  await secondPress;
  h.onBlock(new Int16Array(1024));
  const secondPcm = callsFor(h, "talk_pcm16le")[0];
  secondPcm.d.resolve();
  await settle();
  assert.equal(machine.state, "talking");
  assert.equal(h.micGranted, true);

  firstStart.d.resolve();
  await firstPress;
  assert.equal(machine.state, "talking");
  assert.equal(h.micGranted, true);
  assert.equal(h.captureStops, 1);
  assert.deepEqual(
    callsFor(h, "talk_stop").map((call) => call.data.talkback_session_id),
    ["uuid-1", "uuid-1"]
  );

  machine.notify("pointerup");
  assert.equal(machine.state, "idle");
  assert.equal(h.micGranted, false);
  assert.equal(h.captureStops, 2);
  assert.deepEqual(
    callsFor(h, "talk_stop").map((call) => call.data.talkback_session_id),
    ["uuid-1", "uuid-1", "uuid-2"]
  );
});

for (const settlement of ["resolve", "reject"]) {
  test(`late talk_start ${settlement} keeps compensation on its original transport`, async () => {
    const firstStart = deferred();
    const firstCalls = [];
    const secondCalls = [];
    let transportGeneration = 0;
    const h = makeHarness({ micGranted: true });
    h.ports.serviceFactory = () => {
      const calls = transportGeneration++ === 0 ? firstCalls : secondCalls;
      return (service, data) => {
        calls.push({ service, data });
        if (service === "talk_start" && calls === firstCalls) {
          return firstStart.promise;
        }
        return Promise.resolve();
      };
    };
    const machine = makeMachine(h);
    machine.setReady(true);

    const oldPress = machine.press();
    await settle();
    machine.notify("pointerup");
    assert.deepEqual(firstCalls.map(({ service }) => service), [
      "talk_start",
      "talk_stop",
    ]);

    const newPress = machine.press();
    await newPress;
    assert.deepEqual(secondCalls.map(({ service }) => service), ["talk_start"]);

    if (settlement === "resolve") firstStart.resolve();
    else firstStart.reject(new Error("uncertain transport outcome"));
    await oldPress;
    assert.deepEqual(firstCalls.map(({ service }) => service), [
      "talk_start",
      "talk_stop",
      "talk_stop",
    ]);
    assert.deepEqual(
      firstCalls.map(({ data }) => data.talkback_session_id),
      ["uuid-1", "uuid-1", "uuid-1"]
    );
    assert.deepEqual(secondCalls.map(({ service }) => service), ["talk_start"]);
    machine.notify("pointerup");
    assert.deepEqual(secondCalls.map(({ service }) => service), [
      "talk_start",
      "talk_stop",
    ]);
    assert.equal(secondCalls[1].data.talkback_session_id, "uuid-2");
  });
}

test("PCM captured during talk_start is preserved and sent after start", async () => {
  const h = makeHarness({ micGranted: true });
  const machine = makeMachine(h);
  machine.setReady(true);

  const pressPromise = machine.press();
  await settle();
  const [start] = callsFor(h, "talk_start");
  h.onBlock(new Int16Array(1024));
  assert.equal(callsFor(h, "talk_pcm16le").length, 0);

  start.d.resolve();
  await pressPromise;
  assert.equal(callsFor(h, "talk_pcm16le").length, 1);
  assert.equal(machine.state, "awaiting_first_pcm");
});

test("short hold drops buffered PCM and stops without waiting for acknowledgements", async () => {
  const h = makeHarness({ micGranted: true });
  const machine = makeMachine(h);
  machine.setReady(true);

  const pressPromise = machine.press();
  await settle();
  const [start] = callsFor(h, "talk_start");
  h.onBlock(new Int16Array(1024));
  machine.notify("pointerup");
  assert.equal(h.captureStops, 1);
  assert.equal(machine.state, "idle");
  assert.equal(callsFor(h, "talk_pcm16le").length, 0);
  assert.equal(callsFor(h, "talk_stop").length, 1);

  start.d.resolve();
  await pressPromise;
  assert.equal(callsFor(h, "talk_pcm16le").length, 0);
  assert.equal(callsFor(h, "talk_stop").length, 2);
  assert.deepEqual(
    h.calls.map(({ service }) => service),
    ["talk_start", "talk_stop", "talk_stop"]
  );
  assert.equal(machine.state, "idle");
  assert.equal(h.micGranted, false);
});

test("release while talk_start rejects still compensates the uncertain outcome", async () => {
  const h = makeHarness({ micGranted: true });
  const machine = makeMachine(h);
  machine.setReady(true);
  const pressPromise = machine.press();
  await settle();
  const [start] = callsFor(h, "talk_start");
  machine.notify("pointerup");
  start.d.reject(new Error("nope"));
  await pressPromise;
  assert.equal(callsFor(h, "talk_stop").length, 2);
  assert.equal(machine.state, "idle");
});

test("talk_start rejection surfaces as error and sends one owner-scoped stop", async () => {
  const h = makeHarness({ micGranted: true });
  const machine = makeMachine(h);
  machine.setReady(true);
  const pressPromise = machine.press();
  await settle();
  callsFor(h, "talk_start")[0].d.reject(new Error("talkback is not ready"));
  await pressPromise;
  assert.equal(machine.state, "error");
  assert.ok(machine.detail.includes("talkback is not ready"));
  assert.equal(callsFor(h, "talk_stop").length, 1);
  assert.equal(h.captureStops, 1);
  assert.equal(h.micGranted, false);
});

test("three consecutive pcm failures abort with best-effort stop", async () => {
  const h = makeHarness();
  const machine = makeMachine(h);
  machine.setReady(true);
  const pressPromise = machine.press();
  await settle();
  callsFor(h, "talk_start")[0].d.resolve();
  await pressPromise;

  h.onBlock(new Int16Array(1024 * 3));
  const pcm = callsFor(h, "talk_pcm16le");
  assert.equal(pcm.length, 3);
  pcm[0].d.reject(new Error("e1"));
  pcm[1].d.reject(new Error("e2"));
  pcm[2].d.reject(new Error("e3"));
  await settle();
  assert.equal(machine.state, "error");
  assert.equal(callsFor(h, "talk_stop").length, 1);
  assert.equal(h.captureStops, 1);
});

test("send window: in-flight cap and drop-oldest backlog", async () => {
  const h = makeHarness();
  const machine = makeMachine(h);
  machine.setReady(true);
  const pressPromise = machine.press();
  await settle();
  callsFor(h, "talk_start")[0].d.resolve();
  await pressPromise;

  h.onBlock(new Int16Array(1024 * 8)); // 8 chunks at once
  assert.equal(callsFor(h, "talk_pcm16le").length, MAX_IN_FLIGHT);
  assert.equal(machine.droppedChunks, 8 - MAX_IN_FLIGHT - MAX_BACKLOG);

  callsFor(h, "talk_pcm16le")[0].d.resolve();
  await settle();
  assert.equal(callsFor(h, "talk_pcm16le").length, MAX_IN_FLIGHT + 1);
});

test("release drops a partial chunk and stops in the same tick", async () => {
  const h = makeHarness();
  const machine = makeMachine(h);
  await driveToTalking(h, machine);

  h.onBlock(new Int16Array(500)); // residual only — no service call yet
  assert.equal(callsFor(h, "talk_pcm16le").length, 1);
  machine.notify("pointerup");
  assert.equal(callsFor(h, "talk_pcm16le").length, 1);
  assert.equal(h.calls.at(-1).service, "talk_stop");
  assert.equal(machine.state, "idle");
  assert.equal(h.micGranted, false);
});

test("a second hold gets a fresh session id and reacquires the microphone", async () => {
  const h = makeHarness();
  const machine = makeMachine(h);
  await driveToTalking(h, machine);
  machine.notify("pointerup");
  callsFor(h, "talk_stop")[0].d.resolve();
  await settle();

  assert.equal(h.micAcquires, 1);
  const pressPromise = machine.press();
  await settle();
  assert.equal(h.micAcquires, 2);
  const starts = callsFor(h, "talk_start");
  assert.equal(starts.length, 2);
  assert.equal(starts[1].data.talkback_session_id, "uuid-2");
  starts[1].d.resolve();
  await pressPromise;
  assert.equal(machine.state, "awaiting_first_pcm");
});

test("an unresolved PCM request never blocks owner-scoped stop", async () => {
  const h = makeHarness();
  const machine = makeMachine(h);
  await driveToTalking(h, machine);
  h.onBlock(new Int16Array(1024));
  const pcm = callsFor(h, "talk_pcm16le").at(-1);
  assert.ok(pcm); // intentionally left pending

  machine.notify("pointerup");
  assert.equal(callsFor(h, "talk_stop").length, 1);
  assert.equal(h.captureStops, 1);
  assert.equal(h.micGranted, false);
});

test("an unresolved talk_start still gets an eager owner-scoped stop", async () => {
  const h = makeHarness({ micGranted: true });
  const machine = makeMachine(h);
  machine.setReady(true);
  void machine.press();
  await settle();
  assert.equal(callsFor(h, "talk_start").length, 1);

  machine.notify("pointerup");
  assert.equal(callsFor(h, "talk_stop").length, 1);
  assert.equal(h.captureStops, 1);
  assert.equal(h.micGranted, false);
});

for (const completion of ["resolve", "reject"]) {
  test(`release during capture setup (${completion}) returns idle and permits a new hold`, async () => {
    const captureGate = deferred();
    let firstCapture = true;
    const h = makeHarness({
      micGranted: true,
      captureStartImpl: () => {
        if (!firstCapture) return undefined;
        firstCapture = false;
        return captureGate.promise;
      },
    });
    const machine = makeMachine(h);
    machine.setReady(true);

    const firstPress = machine.press();
    await settle();
    machine.notify("pointerup");
    assert.equal(machine.state, "idle");
    assert.equal(h.calls.length, 0);
    assert.equal(h.micGranted, false);

    if (completion === "resolve") captureGate.resolve();
    else captureGate.reject(new Error("late capture setup failure"));
    await firstPress;
    assert.equal(machine.state, "idle");
    assert.equal(h.calls.length, 0);

    const secondPress = machine.press();
    await settle();
    const starts = callsFor(h, "talk_start");
    assert.equal(starts.length, 1);
    starts[0].d.resolve();
    await secondPress;
    assert.equal(machine.state, "awaiting_first_pcm");
  });
}

test("late capture setup from hold one cannot tear down hold two", async () => {
  const captureGate = deferred();
  let firstCapture = true;
  const h = makeHarness({
    micGranted: true,
    captureStartImpl: () => {
      if (!firstCapture) return undefined;
      firstCapture = false;
      return captureGate.promise;
    },
  });
  const machine = makeMachine(h);
  machine.setReady(true);

  const firstPress = machine.press();
  await settle();
  machine.notify("pointerup");
  const secondPress = machine.press();
  await settle();
  const [secondStart] = callsFor(h, "talk_start");
  secondStart.d.resolve();
  await secondPress;
  h.onBlock(new Int16Array(1024));
  callsFor(h, "talk_pcm16le")[0].d.resolve();
  await settle();
  assert.equal(machine.state, "talking");

  captureGate.resolve();
  await firstPress;
  assert.equal(machine.state, "talking");
  assert.equal(h.micGranted, true);
  machine.notify("pointerup");
  assert.equal(callsFor(h, "talk_stop").length, 1);
  assert.equal(machine.state, "idle");
});

test("late PCM failures from an old hold cannot poison the next hold", async () => {
  const h = makeHarness({ micGranted: true });
  const machine = makeMachine(h);
  machine.setReady(true);

  let pressPromise = machine.press();
  await settle();
  callsFor(h, "talk_start")[0].d.resolve();
  await pressPromise;
  h.onBlock(new Int16Array(1024 * 3));
  const oldPcm = callsFor(h, "talk_pcm16le").slice();
  machine.notify("pointerup");

  pressPromise = machine.press();
  await settle();
  callsFor(h, "talk_start")[1].d.resolve();
  await pressPromise;
  for (const call of oldPcm) call.d.reject(new Error("late old failure"));
  await settle();

  assert.equal(machine.state, "awaiting_first_pcm");
  assert.notEqual(machine.state, "error");
});

test("press while blocked (stream not ready) does nothing", async () => {
  const h = makeHarness();
  const machine = makeMachine(h);
  machine.setReady(false);
  await machine.press();
  assert.equal(h.calls.length, 0);
  assert.equal(machine.state, "blocked");
});

test("mic denial maps to mic_denied and a later press retries", async () => {
  let deny = true;
  const h = makeHarness({
    micAcquireImpl: () => {
      if (deny) {
        const err = new Error("denied");
        err.name = "NotAllowedError";
        throw err;
      }
    },
  });
  const machine = makeMachine(h);
  machine.setReady(true);
  await machine.press();
  assert.equal(machine.state, "mic_denied");
  assert.equal(h.calls.length, 0);

  deny = false;
  const pressPromise = machine.press();
  await settle();
  assert.equal(callsFor(h, "talk_start").length, 1);
  callsFor(h, "talk_start")[0].d.resolve();
  await pressPromise;
  assert.equal(machine.state, "awaiting_first_pcm");
});

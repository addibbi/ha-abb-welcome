/*
 * RateConverter invariants: passthrough at 8 kHz is bit-exact, the fallback
 * decimator preserves DC and in-band speech tones, attenuates content above
 * the output Nyquist (anti-aliasing), converts rates with non-integer ratios
 * (44.1k), and clamps float input to the full signed 16-bit range.
 */

import { test } from "node:test";
import assert from "node:assert/strict";

import {
  RateConverter,
  designLowpassFir,
  floatToInt16,
} from "../../custom_components/abb_welcome/frontend/pcm-worklet.js";

function feed(converter, samples, blockSize = 480) {
  const out = [];
  for (let off = 0; off < samples.length; off += blockSize) {
    const block = samples.subarray(off, Math.min(off + blockSize, samples.length));
    out.push(...converter.process(Float32Array.from(block)));
  }
  return out;
}

function sine(rate, freq, seconds, amplitude) {
  const n = Math.round(rate * seconds);
  const out = new Float32Array(n);
  for (let i = 0; i < n; i++) {
    out[i] = amplitude * Math.sin((2 * Math.PI * freq * i) / rate);
  }
  return out;
}

test("FIR has unity DC gain", () => {
  const fir = designLowpassFir(48000);
  const sum = fir.reduce((a, b) => a + b, 0);
  assert.ok(Math.abs(sum - 1) < 1e-9);
});

test("int16 conversion clamps and scales asymmetrically", () => {
  assert.equal(floatToInt16(1.0), 32767);
  assert.equal(floatToInt16(-1.0), -32768);
  assert.equal(floatToInt16(2.0), 32767);
  assert.equal(floatToInt16(-2.0), -32768);
  assert.equal(floatToInt16(0), 0);
});

test("passthrough at 8000 Hz converts bit-exactly", () => {
  const converter = new RateConverter(8000);
  const out = converter.process(Float32Array.from([0.25, -0.5, 0, 1, -1]));
  assert.deepEqual([...out], [8192, -16384, 0, 32767, -32768]);
});

test("DC survives 48k -> 8k decimation", () => {
  const converter = new RateConverter(48000);
  const input = new Float32Array(48000).fill(0.5);
  const out = feed(converter, input);
  const settled = out.slice(100);
  const target = 0.5 * 32767;
  for (const v of settled) {
    assert.ok(Math.abs(v - target) <= 33, `DC drifted: ${v}`);
  }
});

test("1 kHz tone passes 48k -> 8k with frequency and amplitude intact", () => {
  const converter = new RateConverter(48000);
  const out = feed(converter, sine(48000, 1000, 1, 0.9));
  const window = out.slice(500, 7500);
  let crossings = 0;
  for (let i = 1; i < window.length; i++) {
    if ((window[i - 1] < 0) !== (window[i] < 0)) crossings++;
  }
  const freq = (crossings / 2) * (8000 / window.length);
  assert.ok(Math.abs(freq - 1000) <= 20, `frequency estimate ${freq}`);
  const peak = Math.max(...window.map((v) => Math.abs(v)));
  assert.ok(peak >= 0.85 * 0.9 * 32767, `peak too low: ${peak}`);
});

test("6 kHz tone is attenuated, not aliased into the speech band", () => {
  const converter = new RateConverter(48000);
  const out = feed(converter, sine(48000, 6000, 1, 0.9));
  const settled = out.slice(200);
  const rms = Math.sqrt(
    settled.reduce((acc, v) => acc + v * v, 0) / settled.length
  );
  assert.ok(rms < 0.05 * 32767, `stopband leak, rms=${rms}`);
});

test("44.1k -> 8k handles the non-integer step", () => {
  const converter = new RateConverter(44100);
  const out = feed(converter, new Float32Array(44100).fill(0.25), 441);
  assert.ok(out.length >= 7980 && out.length <= 8000, `length ${out.length}`);
  const settled = out.slice(100);
  const target = 0.25 * 32767;
  for (const v of settled) {
    assert.ok(Math.abs(v - target) <= 33, `DC drifted: ${v}`);
  }
});

test("state carries across arbitrary block boundaries", () => {
  const wholeConverter = new RateConverter(48000);
  const whole = feed(wholeConverter, sine(48000, 700, 0.5, 0.8), 24000);
  const choppedConverter = new RateConverter(48000);
  const chopped = feed(choppedConverter, sine(48000, 700, 0.5, 0.8), 128);
  assert.equal(whole.length, chopped.length);
  for (let i = 0; i < whole.length; i++) {
    assert.ok(Math.abs(whole[i] - chopped[i]) <= 1, `divergence at ${i}`);
  }
});

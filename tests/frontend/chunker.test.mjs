/*
 * PcmChunker / b64FromInt16 invariants: only full chunks are emitted, the
 * residual carries across pushes, flush drains the partial, bytes are strict
 * little-endian s16 in strict base64, and the backend's 160000-byte payload
 * ceiling can never be exceeded by construction.
 */

import { test } from "node:test";
import assert from "node:assert/strict";

import {
  PcmChunker,
  b64FromInt16,
  PCM_SAMPLES_PER_CHUNK,
  MAX_PCM_BYTES,
} from "../../custom_components/abb_welcome/frontend/abb-welcome-intercom-card.js";

test("emits only full chunks and carries the residual across pushes", () => {
  const chunker = new PcmChunker(1024);
  assert.deepEqual(chunker.push(new Int16Array(700)), []);
  assert.equal(chunker.push(new Int16Array(700)).length, 1); // 1400 -> 1 + 376
  assert.equal(chunker.push(new Int16Array(700)).length, 1); // 1076 -> 1 + 52
  const flush = chunker.flush();
  assert.equal(Buffer.from(flush, "base64").length, 52 * 2);
  assert.equal(chunker.flush(), null);
});

test("default chunk is 1024 samples = 2048 bytes", () => {
  const chunker = new PcmChunker();
  assert.equal(PCM_SAMPLES_PER_CHUNK, 1024);
  const [b64] = chunker.push(new Int16Array(PCM_SAMPLES_PER_CHUNK));
  assert.equal(Buffer.from(b64, "base64").length, 2048);
});

test("serializes little-endian: 0x1234 -> 34 12", () => {
  const b64 = b64FromInt16(Int16Array.from([0x1234]));
  assert.deepEqual([...Buffer.from(b64, "base64")], [0x34, 0x12]);
});

test("strict base64 alphabet and byte-exact round-trip", () => {
  const samples = Int16Array.from(
    { length: 1024 },
    (_, i) => ((i * 37 - 16000) % 32768)
  );
  const chunker = new PcmChunker(1024);
  const [b64] = chunker.push(samples);
  assert.match(b64, /^[A-Za-z0-9+/]+={0,2}$/);
  const buf = Buffer.from(b64, "base64");
  assert.equal(buf.length, 2048);
  for (let i = 0; i < samples.length; i++) {
    assert.equal(buf.readInt16LE(i * 2), samples[i]);
  }
});

test("flush emits whole 16-bit samples (even byte count)", () => {
  const chunker = new PcmChunker(1024);
  chunker.push(new Int16Array(333));
  const buf = Buffer.from(chunker.flush(), "base64");
  assert.equal(buf.length % 2, 0);
  assert.equal(buf.length, 333 * 2);
});

test("chunk size can never exceed the talk_pcm16le payload ceiling", () => {
  assert.throws(() => new PcmChunker(MAX_PCM_BYTES / 2 + 1));
  const chunker = new PcmChunker(MAX_PCM_BYTES / 2);
  assert.equal(chunker.push(new Int16Array(MAX_PCM_BYTES / 2)).length, 1);
});

test("inputs above the fromCharCode slice size serialize correctly", () => {
  const chunker = new PcmChunker(1024);
  const chunks = chunker.push(new Int16Array(0x9000));
  assert.equal(chunks.length, 36); // 36864 samples -> 36 full chunks
  const big = b64FromInt16(new Int16Array(0x8001).fill(-2));
  const buf = Buffer.from(big, "base64");
  assert.equal(buf.length, 0x8001 * 2);
  assert.equal(buf.readInt16LE(0x8000 * 2), -2);
});

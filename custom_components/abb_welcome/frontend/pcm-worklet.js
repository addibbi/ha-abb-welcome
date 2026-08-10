/*
 * pcm-worklet.js — microphone capture worklet for the ABB Welcome intercom card.
 *
 * Standalone by design: no import statements (WebKit's support for module
 * imports inside AudioWorklet scripts is unreliable) and every worklet-only
 * global (registerProcessor, AudioWorkletProcessor, sampleRate) is guarded so
 * Node's test runner can import this file directly.
 *
 * Output contract: mono signed 16-bit PCM at 8000 Hz — the exact format the
 * abb_welcome.talk_pcm16le service expects. When the AudioContext already
 * runs at 8000 Hz the converter is a passthrough; otherwise a windowed-sinc
 * FIR low-pass plus fractional-phase decimation keeps mic content above the
 * output Nyquist from aliasing into the speech band.
 */

export const TARGET_RATE = 8000;

export function designLowpassFir(inputRate, taps = 47) {
  // Odd tap count keeps the filter symmetric around a single centre tap.
  const m = taps - 1;
  const cutoff = 3400 / inputRate;
  const h = new Float64Array(taps);
  let sum = 0;
  for (let n = 0; n < taps; n++) {
    const k = n - m / 2;
    const sinc =
      k === 0 ? 2 * Math.PI * cutoff : Math.sin(2 * Math.PI * cutoff * k) / k;
    const hamming = 0.54 - 0.46 * Math.cos((2 * Math.PI * n) / m);
    h[n] = sinc * hamming;
    sum += h[n];
  }
  for (let n = 0; n < taps; n++) h[n] /= sum; // unity DC gain
  return h;
}

export function floatToInt16(sample) {
  const x = sample < -1 ? -1 : sample > 1 ? 1 : sample;
  return x < 0 ? Math.round(x * 32768) : Math.round(x * 32767);
}

export class RateConverter {
  constructor(inputRate, taps = 47) {
    this.inputRate = inputRate;
    this.passthrough = inputRate === TARGET_RATE;
    if (!this.passthrough) {
      this.fir = designLowpassFir(inputRate, taps);
      this.taps = this.fir.length;
      this.step = inputRate / TARGET_RATE;
      this.buf = new Float64Array(0);
      // Position, in this.buf coordinates, of the next output's FIR window.
      this.phase = 0;
    }
  }

  process(float32) {
    if (this.passthrough) {
      const out = new Int16Array(float32.length);
      for (let i = 0; i < float32.length; i++) out[i] = floatToInt16(float32[i]);
      return out;
    }
    const merged = new Float64Array(this.buf.length + float32.length);
    merged.set(this.buf, 0);
    for (let i = 0; i < float32.length; i++) {
      merged[this.buf.length + i] = float32[i];
    }
    this.buf = merged;

    const out = [];
    // Each output interpolates between the FIR taken at floor(phase) and
    // floor(phase)+1, so both full windows must fit in the buffer.
    while (Math.floor(this.phase) + this.taps + 1 <= this.buf.length) {
      const i = Math.floor(this.phase);
      const frac = this.phase - i;
      let y0 = 0;
      let y1 = 0;
      for (let t = 0; t < this.taps; t++) {
        y0 += this.buf[i + t] * this.fir[t];
        y1 += this.buf[i + 1 + t] * this.fir[t];
      }
      out.push(floatToInt16(y0 + (y1 - y0) * frac));
      this.phase += this.step;
    }
    const drop = Math.floor(this.phase);
    if (drop > 0) {
      this.buf = this.buf.slice(drop);
      this.phase -= drop;
    }
    return Int16Array.from(out);
  }
}

if (
  typeof registerProcessor === "function" &&
  typeof AudioWorkletProcessor === "function"
) {
  class PcmCaptureProcessor extends AudioWorkletProcessor {
    constructor() {
      super();
      // `sampleRate` is the AudioWorkletGlobalScope context rate.
      this._converter = new RateConverter(
        typeof sampleRate === "number" ? sampleRate : TARGET_RATE
      );
      this._stopped = false;
      this.port.onmessage = (event) => {
        if (event.data && event.data.cmd === "stop") this._stopped = true;
      };
    }

    process(inputs) {
      if (this._stopped) return false;
      const channel = inputs[0] && inputs[0][0];
      if (channel && channel.length) {
        const block = this._converter.process(channel);
        if (block.length) this.port.postMessage(block, [block.buffer]);
      }
      return true;
    }
  }

  registerProcessor("abb-pcm-capture", PcmCaptureProcessor);
}

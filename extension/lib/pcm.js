// Pure audio maths shared by the AudioWorklet (pcm-worklet.js) and the Node unit tests.
// No browser or extension APIs in this file.
//
// Target format, required by the backend (backend/protocol.py) and by Gnani Prisma:
// 16,000 Hz, mono, signed 16-bit little-endian PCM, in frames of 512 samples (1,024 bytes, 32 ms).

export const TARGET_SAMPLE_RATE = 16000;
export const FRAME_SAMPLES = 512;
export const FRAME_BYTES = FRAME_SAMPLES * 2;

/** Average any number of channels into one. `channels` is an array of equal-length Float32Arrays. */
export function downmix(channels) {
  if (!channels || channels.length === 0) return new Float32Array(0);
  if (channels.length === 1) return channels[0];
  const out = new Float32Array(channels[0].length);
  for (const channel of channels) {
    for (let i = 0; i < out.length; i++) out[i] += channel[i];
  }
  for (let i = 0; i < out.length; i++) out[i] /= channels.length;
  return out;
}

/**
 * Streaming sample-rate converter (windowed-sinc interpolation with a low-pass at the lower of
 * the two Nyquist limits, so downsampling does not alias). Feed it blocks of any size; state
 * carries over between calls, so the output is the same however the input is chunked.
 */
export class StreamingResampler {
  constructor(sourceRate, targetRate = TARGET_SAMPLE_RATE, zeroCrossings = 12) {
    if (!(sourceRate > 0) || !(targetRate > 0)) throw new Error("sample rates must be positive");
    this.sourceRate = sourceRate;
    this.targetRate = targetRate;
    this.passthrough = sourceRate === targetRate;
    this.step = sourceRate / targetRate; // input samples consumed per output sample
    // Cut-off as a fraction of the source sample rate's Nyquist, with a little guard band.
    this.cutoff = 0.9 * Math.min(1, targetRate / sourceRate);
    this.halfWidth = Math.ceil(zeroCrossings / this.cutoff); // kernel reach, in input samples
    this.buffer = new Float32Array(this.halfWidth); // starts with silence as "history"
    this.position = this.halfWidth; // where the next output sample sits inside `buffer`
  }

  /** @param {Float32Array} input @returns {Float32Array} */
  process(input) {
    if (this.passthrough) return input;
    const merged = new Float32Array(this.buffer.length + input.length);
    merged.set(this.buffer);
    merged.set(input, this.buffer.length);

    const { halfWidth, cutoff, step } = this;
    const out = new Float32Array(Math.ceil(merged.length / step) + 1); // upper bound; trimmed below
    let position = this.position;
    let count = 0;
    while (position + halfWidth < merged.length) {
      const centre = Math.floor(position);
      let sum = 0;
      let weightSum = 0;
      for (let i = centre - halfWidth + 1; i <= centre + halfWidth; i++) {
        const x = i - position; // distance from the output instant, in input samples
        const w = 0.5 * (1 + Math.cos((Math.PI * x) / halfWidth)); // Hann window
        const y = cutoff * x;
        const weight = (y === 0 ? 1 : Math.sin(Math.PI * y) / (Math.PI * y)) * w;
        sum += merged[i] * weight;
        weightSum += weight;
      }
      out[count++] = sum / weightSum; // normalised: unity gain at DC
      position += step;
    }

    // Keep only what the next call still needs as history.
    const drop = Math.max(0, Math.floor(position) - halfWidth);
    this.buffer = merged.slice(drop);
    this.position = position - drop;
    return out.subarray(0, count);
  }
}

/** Float samples in [-1, 1] → Int16, clipping anything louder. */
export function floatToInt16(samples) {
  const out = new Int16Array(samples.length);
  for (let i = 0; i < samples.length; i++) {
    const s = Math.max(-1, Math.min(1, samples[i]));
    out[i] = Math.round(s * 32767);
  }
  return out;
}

/** Collects samples and hands back complete fixed-size frames. */
export class Framer {
  constructor(frameSamples = FRAME_SAMPLES) {
    this.frameSamples = frameSamples;
    this.frame = new Float32Array(frameSamples);
    this.filled = 0;
  }

  /** @param {Float32Array} samples @returns {Float32Array[]} zero or more full frames (copies) */
  push(samples) {
    const frames = [];
    let offset = 0;
    while (offset < samples.length) {
      const take = Math.min(this.frameSamples - this.filled, samples.length - offset);
      this.frame.set(samples.subarray(offset, offset + take), this.filled);
      this.filled += take;
      offset += take;
      if (this.filled === this.frameSamples) {
        frames.push(this.frame.slice());
        this.filled = 0;
      }
    }
    return frames;
  }
}

/** Root-mean-square level of a block, 0..1. */
export function rms(samples) {
  if (samples.length === 0) return 0;
  let sum = 0;
  for (let i = 0; i < samples.length; i++) sum += samples[i] * samples[i];
  return Math.sqrt(sum / samples.length);
}

/**
 * Whole capture chain for one audio stream: channels at `sourceRate` in, ready-to-send frames out.
 * Each frame is { pcm: ArrayBuffer (1,024 bytes, Int16 little-endian), level: 0..1 }.
 */
export class PcmEncoder {
  constructor(sourceRate) {
    this.resampler = new StreamingResampler(sourceRate, TARGET_SAMPLE_RATE);
    this.framer = new Framer(FRAME_SAMPLES);
  }

  push(channels) {
    const mono = downmix(channels);
    if (mono.length === 0) return [];
    return this.framer.push(this.resampler.process(mono)).map((frame) => ({
      pcm: int16ToLittleEndianBytes(floatToInt16(frame)),
      level: rms(frame),
    }));
  }
}

/** Int16Array → ArrayBuffer in little-endian byte order regardless of the machine's endianness. */
export function int16ToLittleEndianBytes(samples) {
  const buffer = new ArrayBuffer(samples.length * 2);
  const view = new DataView(buffer);
  for (let i = 0; i < samples.length; i++) view.setInt16(i * 2, samples[i], true);
  return buffer;
}

// Unit tests for the capture audio maths (extension/lib/pcm.js). Run: node --test tests/extension/
import assert from "node:assert/strict";
import { test } from "node:test";

import {
  FRAME_BYTES,
  FRAME_SAMPLES,
  Framer,
  PcmEncoder,
  StreamingResampler,
  TARGET_SAMPLE_RATE,
  downmix,
  floatToInt16,
  int16ToLittleEndianBytes,
  rms,
} from "../../extension/lib/pcm.js";

function tone(freq, rate, seconds, amp = 0.5) {
  const out = new Float32Array(Math.round(rate * seconds));
  for (let i = 0; i < out.length; i++) out[i] = amp * Math.sin((2 * Math.PI * freq * i) / rate);
  return out;
}

/** Frequency estimate from zero crossings, ignoring the filter's start-up region. */
function dominantFrequency(samples, rate) {
  let crossings = 0;
  const start = 400;
  for (let i = start + 1; i < samples.length; i++) {
    if (samples[i - 1] < 0 && samples[i] >= 0) crossings++;
  }
  return (crossings * rate) / (samples.length - start);
}

function resampleInBlocks(input, sourceRate, blockSize) {
  const resampler = new StreamingResampler(sourceRate, TARGET_SAMPLE_RATE);
  const parts = [];
  for (let i = 0; i < input.length; i += blockSize) parts.push(resampler.process(input.subarray(i, i + blockSize)));
  const out = new Float32Array(parts.reduce((n, p) => n + p.length, 0));
  let offset = 0;
  for (const part of parts) {
    out.set(part, offset);
    offset += part.length;
  }
  return out;
}

test("frame constants match what the backend and Prisma require", () => {
  assert.equal(TARGET_SAMPLE_RATE, 16000);
  assert.equal(FRAME_SAMPLES, 512);
  assert.equal(FRAME_BYTES, 1024);
});

test("48 kHz → 16 kHz keeps pitch, level and duration", () => {
  const out = resampleInBlocks(tone(440, 48000, 1), 48000, 128);
  assert.ok(Math.abs(out.length - 16000) <= 40, `length ${out.length}`); // minus the filter's look-ahead
  assert.ok(Math.abs(dominantFrequency(out, 16000) - 440) < 3);
  const level = rms(out.subarray(1000, out.length - 100));
  assert.ok(Math.abs(level - 0.5 / Math.SQRT2) < 0.01, `rms ${level}`);
});

test("44.1 kHz → 16 kHz (non-integer ratio) keeps pitch and level", () => {
  const out = resampleInBlocks(tone(1000, 44100, 1), 44100, 128);
  assert.ok(Math.abs(out.length - 16000) <= 40, `length ${out.length}`);
  assert.ok(Math.abs(dominantFrequency(out, 16000) - 1000) < 5);
  assert.ok(Math.abs(rms(out.subarray(1000, out.length - 100)) - 0.5 / Math.SQRT2) < 0.01);
});

test("content above the new Nyquist limit is removed, not aliased", () => {
  // 12 kHz cannot exist in 16 kHz audio; without the low-pass it would fold down to 4 kHz.
  const out = resampleInBlocks(tone(12000, 48000, 1), 48000, 128);
  const level = rms(out.subarray(1000, out.length - 100));
  assert.ok(level < 0.5 / Math.SQRT2 / 100, `aliased level ${level}`); // more than 40 dB down
});

test("speech-band content just below the cut-off survives", () => {
  const out = resampleInBlocks(tone(6000, 48000, 1), 48000, 128);
  assert.ok(rms(out.subarray(1000, out.length - 100)) > 0.5 / Math.SQRT2 * 0.9);
});

test("output does not depend on how the input is chunked", () => {
  const input = tone(700, 48000, 0.5);
  const whole = resampleInBlocks(input, 48000, input.length);
  for (const blockSize of [128, 1000, 4097]) {
    const chunked = resampleInBlocks(input, 48000, blockSize);
    assert.equal(chunked.length, whole.length, `block ${blockSize}`);
    for (let i = 0; i < whole.length; i++) {
      assert.ok(Math.abs(chunked[i] - whole[i]) < 1e-6, `block ${blockSize}, sample ${i}`);
    }
  }
});

test("16 kHz input is passed through untouched; silence stays silent", () => {
  const input = tone(300, 16000, 0.1);
  assert.equal(new StreamingResampler(16000, 16000).process(input), input);
  const quiet = resampleInBlocks(new Float32Array(4800), 48000, 128);
  assert.ok(quiet.every((s) => s === 0));
  assert.throws(() => new StreamingResampler(0, 16000));
});

test("downmix averages channels", () => {
  const left = Float32Array.from([1, 1, -1]);
  const right = Float32Array.from([0, -1, -1]);
  assert.deepEqual(Array.from(downmix([left, right])), [0.5, 0, -1]);
  assert.equal(downmix([left]), left);
  assert.equal(downmix([]).length, 0);
});

test("float → Int16 clips and is written little-endian", () => {
  const ints = floatToInt16(Float32Array.from([0, 1, -1, 2, -2, 0.5]));
  assert.deepEqual(Array.from(ints), [0, 32767, -32767, 32767, -32767, 16384]);
  const bytes = new Uint8Array(int16ToLittleEndianBytes(Int16Array.from([1, -2, 0x1234])));
  assert.deepEqual(Array.from(bytes), [0x01, 0x00, 0xfe, 0xff, 0x34, 0x12]);
});

test("framer emits exact 512-sample frames and keeps the remainder", () => {
  const framer = new Framer();
  assert.equal(framer.push(new Float32Array(300)).length, 0);
  const frames = framer.push(Float32Array.from({ length: 1500 }, (_, i) => i));
  assert.equal(frames.length, 3); // 300 + 1500 = 1800 = 3 × 512 + 264
  assert.ok(frames.every((f) => f.length === 512));
  assert.equal(frames[0][300], 0); // first new sample lands right after the 300 buffered ones
  assert.equal(frames[1][0], 212);
  assert.equal(framer.filled, 264);
  frames[0][0] = 99; // frames are copies, not views into the framer's buffer
  assert.notEqual(framer.frame[0], 99);
});

test("encoder turns 48 kHz stereo render quanta into 1,024-byte frames at real-time rate", () => {
  const encoder = new PcmEncoder(48000);
  const left = tone(440, 48000, 2);
  const right = tone(440, 48000, 2);
  const frames = [];
  for (let i = 0; i + 128 <= left.length; i += 128) {
    frames.push(...encoder.push([left.subarray(i, i + 128), right.subarray(i, i + 128)]));
  }
  // 2 s of audio = 32,000 samples at 16 kHz = 62 full frames (62.5 minus look-ahead)
  assert.equal(frames.length, 62);
  for (const frame of frames) {
    assert.ok(frame.pcm instanceof ArrayBuffer);
    assert.equal(frame.pcm.byteLength, 1024);
  }
  assert.ok(Math.abs(frames[10].level - 0.5 / Math.SQRT2) < 0.01);
  const samples = new Int16Array(frames[10].pcm);
  assert.ok(Math.max(...samples) > 16000 && Math.max(...samples) < 16500); // 0.5 amplitude
  assert.deepEqual(encoder.push([]), []);
});

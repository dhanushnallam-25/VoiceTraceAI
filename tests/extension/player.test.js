// Unit tests for translated-speech playback (extension/lib/player.js) against a fake AudioContext.
import assert from "node:assert/strict";
import { test } from "node:test";

import { SpeechPlayer, int16LeToFloat32 } from "../../extension/lib/player.js";
import { AUDIO_MODES, DUCKED_GAIN, originalGain } from "../../extension/lib/settings.js";

const RATE = 24000;

/** PCM bytes for `samples` Int16 values (little-endian). */
function pcm(samples) {
  const buffer = new ArrayBuffer(samples.length * 2);
  const view = new DataView(buffer);
  samples.forEach((s, i) => view.setInt16(i * 2, s, true));
  return buffer;
}
const chunk = (seconds, value = 1000) => pcm(new Array(Math.round(seconds * RATE)).fill(value));

class FakeContext {
  constructor() {
    this.currentTime = 0;
    this.sampleRate = RATE;
    this.destination = { name: "speakers" };
    this.started = []; // every source that was started, in order
    this.gains = [];
  }
  createGain() {
    const node = { gain: { value: 1, ramps: [], setTargetAtTime(value, time, constant) { this.value = value; this.ramps.push([value, time, constant]); } }, connectedTo: null, connect(target) { this.connectedTo = target; return target; } };
    this.gains.push(node);
    return node;
  }
  createBuffer(channels, length, sampleRate) {
    const data = new Float32Array(length);
    return { numberOfChannels: channels, length, sampleRate, duration: length / sampleRate, getChannelData: () => data };
  }
  createBufferSource() {
    const context = this;
    return {
      buffer: null, onended: null, startTime: null, stopped: false, connectedTo: null,
      connect(target) { this.connectedTo = target; },
      start(time) { this.startTime = time; context.started.push(this); },
      stop() { this.stopped = true; },
      get endTime() { return this.startTime + this.buffer.duration; },
    };
  }
  /** Move the clock forward and fire `onended` for every source that has finished by then. */
  advanceTo(time) {
    this.currentTime = time;
    for (const source of this.started) {
      if (!source.stopped && !source.finished && source.endTime <= time + 1e-9) {
        source.finished = true;
        source.onended?.();
      }
    }
  }
}

function setup(options = {}) {
  const context = new FakeContext();
  const timers = [];
  const playing = [];
  const utterances = [];
  const player = new SpeechPlayer({
    context,
    timers: {
      setTimeout: (fn, ms) => { const t = { fn, ms, cancelled: false, fired: false }; timers.push(t); return t; },
      clearTimeout: (t) => { if (t) t.cancelled = true; },
    },
    onPlayingChange: (value) => playing.push(value),
    onUtteranceStart: (id, at) => utterances.push([id, at]),
    ...options,
  });
  const fireTimers = () => timers.filter((t) => !t.cancelled && !t.fired).forEach((t) => { t.fired = true; t.fn(); });
  const pendingTimers = () => timers.filter((t) => !t.cancelled && !t.fired).length;
  return { context, player, playing, utterances, fireTimers, pendingTimers };
}

const near = (actual, expected, message) => assert.ok(Math.abs(actual - expected) < 1e-9, `${message ?? ""} expected ${expected}, got ${actual}`);

// ------------------------------------------------------------------ decoding

test("Int16 little-endian bytes decode to floats in [-1, 1)", () => {
  const floats = int16LeToFloat32(pcm([0, 16384, -16384, 32767, -32768]));
  assert.deepEqual(Array.from(floats), [0, 0.5, -0.5, 32767 / 32768, -1]);
  const bytes = new Uint8Array([0x34, 0x12, 0xfe, 0xff]); // 0x1234, -2
  assert.deepEqual(Array.from(int16LeToFloat32(bytes.buffer)), [0x1234 / 32768, -2 / 32768]);
});

test("decoding accepts typed-array views and ignores an odd trailing byte", () => {
  const backing = new Uint8Array([0xff, 0x00, 0x40, 0x00, 0xc0, 0x7f]);
  const view = backing.subarray(1, 6); // bytes 00 40 | 00 c0 | 7f(left over)
  assert.deepEqual(Array.from(int16LeToFloat32(view)), [0.5, -0.5]);
  assert.equal(int16LeToFloat32(new ArrayBuffer(0)).length, 0);
});

// ------------------------------------------------------------------ scheduling

test("chunks of one utterance are scheduled back-to-back on the context clock", () => {
  const { context, player, utterances } = setup();
  context.currentTime = 10;
  player.begin("m1", RATE);
  const starts = [0.1, 0.1, 0.05].map((seconds) => player.enqueue("m1", chunk(seconds)));
  near(starts[0], 10.06, "first chunk starts a little ahead of now:");
  near(starts[1], 10.16);
  near(starts[2], 10.26);
  near(player.nextStartTime, 10.31);
  near(player.queuedSeconds, 0.31);
  assert.deepEqual(utterances, [["m1", 10.06]]);
  assert.equal(context.started.length, 3);
  for (let i = 1; i < context.started.length; i++) {
    near(context.started[i].startTime, context.started[i - 1].endTime, `chunk ${i} joins the previous one:`);
  }
  // decoded samples reached the buffers at the right rate, routed through the player's gain
  assert.equal(context.started[0].buffer.sampleRate, RATE);
  assert.equal(context.started[0].buffer.length, 2400);
  near(context.started[0].buffer.getChannelData(0)[0], 1000 / 32768);
  assert.equal(context.started[0].connectedTo, player.output);
  assert.equal(player.output.connectedTo, context.destination);
});

test("scheduling uses exact sample counts, so long streams do not drift", () => {
  const { context, player } = setup();
  player.begin("m1", RATE);
  for (let i = 0; i < 300; i++) player.enqueue("m1", pcm(new Array(2401).fill(1))); // awkward chunk size
  near(player.nextStartTime, 0.06 + (300 * 2401) / RATE);
  assert.equal(context.started.length, 300);
});

test("a second utterance queues behind the first with a short pause, never overlapping", () => {
  const { context, player, utterances } = setup();
  player.begin("m1", RATE);
  player.enqueue("m1", chunk(2.0));
  player.end("m1");
  // The backend sends faster than real time: m2 arrives while m1 has barely started playing.
  context.advanceTo(0.3);
  player.begin("m2", RATE);
  const m2a = player.enqueue("m2", chunk(0.1));
  const m2b = player.enqueue("m2", chunk(0.1));
  near(m2a, 2.06 + 0.25, "m2 starts after m1 ends plus the gap:");
  near(m2b, m2a + 0.1);
  assert.deepEqual(utterances.map((u) => u[0]), ["m1", "m2"]);
  const [first, second] = context.started;
  assert.ok(second.startTime >= first.endTime, "no overlap");
});

test("after the queue has drained, the next utterance starts right away", () => {
  const { context, player } = setup();
  player.begin("m1", RATE);
  player.enqueue("m1", chunk(0.5));
  player.end("m1");
  context.advanceTo(5);
  player.begin("m2", RATE);
  near(player.enqueue("m2", chunk(0.1)), 5.06);
});

test("if the network falls behind mid-utterance, playback resumes immediately and counts an underrun", () => {
  const { context, player } = setup();
  player.begin("m1", RATE);
  player.enqueue("m1", chunk(0.1)); // ends at 0.16
  context.advanceTo(1.0); // next chunk is late
  near(player.enqueue("m1", chunk(0.1)), 1.06);
  assert.equal(player.underruns, 1);
});

test("chunks for an unknown or finished utterance are ignored", () => {
  const { context, player } = setup();
  assert.equal(player.enqueue("m1", chunk(0.1)), null); // no begin()
  player.begin("m1", RATE);
  assert.equal(player.enqueue("other", chunk(0.1)), null);
  assert.equal(player.enqueue("m1", new ArrayBuffer(0)), null);
  player.end("m1");
  assert.equal(player.enqueue("m1", chunk(0.1)), null);
  assert.equal(context.started.length, 0);
});

// ------------------------------------------------------------------ playing state / ducking

test("playing turns on with the first chunk and off only after the whole queue has drained", () => {
  const { context, player, playing, fireTimers, pendingTimers } = setup();
  player.begin("m1", RATE);
  player.enqueue("m1", chunk(0.5));
  player.enqueue("m1", chunk(0.5));
  assert.deepEqual(playing, [true]);
  context.advanceTo(0.7); // first chunk done, second still playing
  assert.equal(pendingTimers(), 0);
  assert.equal(player.playing, true);
  context.advanceTo(1.2); // everything played
  assert.equal(player.playing, true, "held briefly so the duck does not pump between utterances");
  assert.equal(pendingTimers(), 1);
  fireTimers();
  assert.deepEqual(playing, [true, false]);
});

test("a new utterance arriving during the hold keeps playing on (no duck flutter)", () => {
  const { context, player, playing, fireTimers, pendingTimers } = setup();
  player.begin("m1", RATE);
  player.enqueue("m1", chunk(0.2));
  player.end("m1");
  context.advanceTo(0.3);
  assert.equal(pendingTimers(), 1);
  player.begin("m2", RATE);
  player.enqueue("m2", chunk(0.2));
  assert.equal(pendingTimers(), 0, "hold timer cancelled");
  fireTimers();
  assert.deepEqual(playing, [true]);
});

test("ducking state follows playback: full → ducked while speaking → full again", () => {
  const { context, player, fireTimers } = setup();
  const levels = [];
  let translationMuted = false;
  const apply = () => levels.push(originalGain(AUDIO_MODES.DUCK, player.playing && !translationMuted));
  player.onPlayingChange = apply;
  apply();
  player.begin("m1", RATE);
  player.enqueue("m1", chunk(0.3));
  context.advanceTo(0.4);
  fireTimers();
  assert.deepEqual(levels, [1, DUCKED_GAIN, 1]);
  assert.equal(DUCKED_GAIN, 0.15);
  // other modes
  assert.equal(originalGain(AUDIO_MODES.PASSTHROUGH, true), 1);
  assert.equal(originalGain(AUDIO_MODES.MUTE, false), 0);
  // translation muted → the call is not ducked under silence
  translationMuted = true;
  player.begin("m2", RATE);
  player.enqueue("m2", chunk(0.1));
  assert.equal(levels.at(-1), 1);
});

// ------------------------------------------------------------------ stop / abort / volume

test("flush stops every queued buffer at once and resets the queue", () => {
  const { context, player, playing, pendingTimers } = setup();
  player.begin("m1", RATE);
  player.enqueue("m1", chunk(1));
  player.enqueue("m1", chunk(1));
  player.begin("m2", RATE);
  player.enqueue("m2", chunk(1));
  context.advanceTo(0.5);
  player.flush();
  assert.ok(context.started.every((source) => source.stopped), "all three sources stopped");
  assert.equal(player.sources.size, 0);
  assert.equal(player.queuedSeconds, 0);
  assert.deepEqual(playing, [true, false]);
  assert.equal(pendingTimers(), 0);
  assert.equal(player.enqueue("m2", chunk(0.1)), null, "late chunks of the flushed utterance are dropped");
  // a stopped source's ended event must not disturb the state
  context.started.forEach((source) => source.onended?.());
  assert.deepEqual(playing, [true, false]);
  // and playback works again afterwards
  player.begin("m3", RATE);
  near(player.enqueue("m3", chunk(0.1)), 0.56);
  assert.deepEqual(playing, [true, false, true]);
});

test("an aborted utterance is cut, the others keep playing", () => {
  const { context, player } = setup();
  player.begin("m1", RATE);
  player.enqueue("m1", chunk(0.5));
  player.end("m1");
  player.begin("m2", RATE);
  player.enqueue("m2", chunk(0.5));
  player.enqueue("m2", chunk(0.5));
  player.end("m2", true); // synthesis failed part-way
  const [m1, m2a, m2b] = context.started;
  assert.deepEqual([m1.stopped, m2a.stopped, m2b.stopped], [false, true, true]);
  assert.equal(player.sources.size, 1);
  assert.equal(player.playing, true);
});

test("volume and mute act on the player's output gain only", () => {
  const { player } = setup();
  player.setVolume(0.4);
  assert.equal(player.output.gain.value, 0.4);
  player.setMuted(true);
  assert.equal(player.output.gain.value, 0);
  player.setVolume(0.8); // changing volume while muted stays silent…
  assert.equal(player.output.gain.value, 0);
  player.setMuted(false); // …and is applied on unmute
  assert.equal(player.output.gain.value, 0.8);
  player.setVolume(7);
  assert.equal(player.output.gain.value, 1);
  player.setVolume("nonsense");
  assert.equal(player.output.gain.value, 0);
});

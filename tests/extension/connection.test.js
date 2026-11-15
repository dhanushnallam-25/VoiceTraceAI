// Unit tests for BackendConnection with a scripted WebSocket and manual timers (no network).
import assert from "node:assert/strict";
import { test } from "node:test";

import { BackendConnection, CONNECTION_STATE } from "../../extension/lib/connection.js";

class FakeSocket {
  static instances = [];
  constructor(url) {
    this.url = url;
    this.readyState = 0;
    this.bufferedAmount = 0;
    this.sent = [];
    this.closedWith = null;
    FakeSocket.instances.push(this);
  }
  send(data) { this.sent.push(data); }
  close(code) { this.closedWith = code; this.readyState = 3; this.onclose?.({ code }); }
  // test helpers
  open() { this.readyState = 1; this.onopen?.(); }
  serverText(obj) { this.onmessage?.({ data: JSON.stringify(obj) }); }
  serverBinary(buffer) { this.onmessage?.({ data: buffer }); }
  serverClose(code) { this.readyState = 3; this.onclose?.({ code }); }
  get json() { return this.sent.filter((s) => typeof s === "string").map((s) => JSON.parse(s)); }
  get binary() { return this.sent.filter((s) => typeof s !== "string"); }
}

function setup(overrides = {}) {
  FakeSocket.instances = [];
  const timers = [];
  let clock = 1000;
  const events = { states: [], ready: [], messages: [], audio: [], pings: [] };
  const connection = new BackendConnection({
    url: "ws://127.0.0.1:8765/ws",
    token: "tok",
    targetLang: "en-IN",
    WebSocketImpl: FakeSocket,
    timers: {
      setTimeout: (fn, ms) => { const t = { fn, ms, cancelled: false }; timers.push(t); return t; },
      clearTimeout: (t) => { if (t) t.cancelled = true; },
    },
    now: () => clock,
    handlers: {
      onState: (state, detail) => events.states.push([state, detail]),
      onReady: (m) => events.ready.push(m),
      onMessage: (m) => events.messages.push(m),
      onAudio: (a) => events.audio.push(a),
      onPing: (ms) => events.pings.push(ms),
    },
    ...overrides,
  });
  const fire = (ms) => {
    const timer = timers.find((t) => !t.cancelled && !t.fired && t.ms === ms);
    assert.ok(timer, `no pending ${ms} ms timer; pending: ${timers.filter((t) => !t.cancelled && !t.fired).map((t) => t.ms)}`);
    timer.fired = true;
    timer.fn();
  };
  const pending = () => timers.filter((t) => !t.cancelled && !t.fired).map((t) => t.ms);
  const ready = (socket = FakeSocket.instances.at(-1)) => {
    socket.open();
    socket.serverText({ type: "ready", session_id: "s".repeat(32), providers: { stt: "a", translation: "b", tts: "c", mock: false } });
    return socket;
  };
  return { connection, events, fire, pending, ready, advance: (ms) => { clock += ms; } };
}

const frame = () => new ArrayBuffer(1024);

test("handshake: hello first, audio only after ready", () => {
  const { connection, events } = setup();
  connection.start();
  const socket = FakeSocket.instances[0];
  assert.equal(socket.url, "ws://127.0.0.1:8765/ws");
  assert.equal(socket.binaryType, "arraybuffer");
  assert.equal(connection.sendAudio(frame()), false); // socket not open yet
  socket.open();
  assert.deepEqual(socket.json, [{ type: "hello", token: "tok", target_lang: "en-IN", client_version: "0.1.0", protocol_version: 1, sample_rate: 16000 }]);
  assert.equal(connection.sendAudio(frame()), false); // open but not ready
  socket.serverText({ type: "ready", session_id: "abc" });
  assert.equal(connection.state, CONNECTION_STATE.READY);
  assert.equal(events.ready[0].session_id, "abc");
  assert.equal(connection.sendAudio(frame()), true);
  assert.equal(socket.binary.length, 1);
  assert.deepEqual([connection.framesSent, connection.framesDropped], [1, 2]);
  assert.deepEqual(events.states.map((s) => s[0]), ["connecting", "ready"]);
});

test("frames are dropped, not queued, when the socket is backed up or the frame is invalid", () => {
  const { connection, ready } = setup();
  connection.start();
  const socket = ready();
  socket.bufferedAmount = 70000;
  assert.equal(connection.sendAudio(frame()), false);
  socket.bufferedAmount = 0;
  assert.equal(connection.sendAudio(new ArrayBuffer(0)), false);
  assert.equal(connection.sendAudio(new ArrayBuffer(64002)), false);
  assert.equal(connection.sendAudio(frame()), true);
  assert.deepEqual([connection.framesSent, connection.framesDropped, socket.binary.length], [1, 3, 1]);
});

test("server messages and audio are routed to the handlers", () => {
  const { connection, events, ready } = setup();
  connection.start();
  const socket = ready();
  socket.serverText({ type: "status", code: "pipeline_ready", message: "ok" });
  socket.serverText({ type: "transcript_final", message_id: "m1", text: "नमस्ते", detected_lang: "hi-IN" });
  socket.serverText({ type: "audio_chunk", message_id: "m1", seq: 0, byte_length: 8 });
  socket.serverBinary(new ArrayBuffer(8));
  socket.serverBinary(new ArrayBuffer(8)); // no announcement → ignored
  socket.serverText("garbage");
  assert.deepEqual(events.messages.map((m) => m.type), ["status", "transcript_final", "audio_chunk"]);
  assert.equal(events.audio.length, 1);
  assert.deepEqual([events.audio[0].messageId, events.audio[0].seq, events.audio[0].pcm.byteLength], ["m1", 0, 8]);
});

test("ping is sent every 5 s and the round trip is reported", () => {
  const { connection, events, fire, ready, advance } = setup();
  connection.start();
  const socket = ready();
  fire(5000);
  assert.deepEqual(socket.json.at(-1), { type: "ping", t: 1000 });
  advance(42);
  socket.serverText({ type: "pong", t: 1000 });
  assert.deepEqual(events.pings, [42]);
  fire(5000); // rescheduled
  assert.equal(socket.json.filter((m) => m.type === "ping").length, 2);
});

test("language change is sent now and remembered for the next reconnect", () => {
  const { connection, fire, ready } = setup();
  connection.start();
  const socket = ready();
  connection.setTargetLang("kn-IN");
  assert.deepEqual(socket.json.at(-1), { type: "config_update", target_lang: "kn-IN" });
  socket.serverClose(1006);
  fire(1000);
  FakeSocket.instances[1].open();
  assert.equal(FakeSocket.instances[1].json[0].target_lang, "kn-IN");
});

test("lost connection: reconnects with growing delays, resets after success", () => {
  const { connection, events, fire, pending, ready } = setup();
  connection.start();
  ready().serverClose(1006);
  assert.equal(connection.state, CONNECTION_STATE.WAITING);
  assert.match(events.states.at(-1)[1], /Cannot reach the backend.*Retrying in 1 s/);
  assert.equal(connection.sendAudio(frame()), false);
  fire(1000);
  FakeSocket.instances[1].serverClose(1006); // backend still down
  assert.match(events.states.at(-1)[1], /Retrying in 2 s/);
  fire(2000);
  FakeSocket.instances[2].serverClose(1006);
  fire(4000);
  ready(FakeSocket.instances[3]);
  assert.equal(connection.state, CONNECTION_STATE.READY);
  assert.equal(connection.attempt, 0);
  FakeSocket.instances[3].serverClose(1011);
  assert.match(events.states.at(-1)[1], /internal error.*Retrying in 1 s/); // back to the shortest delay
  assert.deepEqual(pending(), [1000]);
});

test("wrong token is fatal: clear message, no reconnect", () => {
  const { connection, events, pending } = setup();
  connection.start();
  const socket = FakeSocket.instances[0];
  socket.open();
  socket.serverText({ type: "error", code: "unauthorized", message: "invalid client token" });
  socket.serverClose(4401);
  assert.equal(connection.state, CONNECTION_STATE.FAILED);
  assert.match(events.states.at(-1)[1], /Invalid client token/);
  assert.deepEqual(pending(), []);
  assert.equal(FakeSocket.instances.length, 1);
  assert.equal(events.messages[0].code, "unauthorized");
});

test("no reply to hello: the attempt is abandoned and retried", () => {
  const { connection, fire } = setup();
  connection.start();
  const socket = FakeSocket.instances[0];
  socket.open();
  fire(8000); // ready timeout
  assert.equal(socket.closedWith, 4000);
  assert.equal(connection.state, CONNECTION_STATE.WAITING);
  fire(1000);
  assert.equal(FakeSocket.instances.length, 2);
});

test("stop sends stop, closes with 1000 and cancels everything", () => {
  const { connection, events, pending, ready } = setup();
  connection.start();
  const socket = ready();
  connection.stop();
  assert.deepEqual(socket.json.at(-1), { type: "stop" });
  assert.equal(socket.closedWith, 1000);
  assert.equal(connection.state, CONNECTION_STATE.IDLE);
  assert.deepEqual(pending(), []);
  assert.equal(FakeSocket.instances.length, 1); // the close did not trigger a reconnect
  assert.equal(connection.sendAudio(frame()), false);
  assert.equal(events.states.at(-1)[0], "idle");
});

test("stop while waiting to reconnect cancels the retry", () => {
  const { connection, pending, ready } = setup();
  connection.start();
  ready().serverClose(1006);
  assert.deepEqual(pending(), [1000]);
  connection.stop();
  assert.deepEqual(pending(), []);
});

test("a WebSocket constructor that throws is reported as a failure", () => {
  class Throwing { constructor() { throw new Error("blocked"); } }
  const { connection, events } = setup({ WebSocketImpl: Throwing });
  connection.start();
  assert.equal(connection.state, CONNECTION_STATE.FAILED);
  assert.match(events.states.at(-1)[1], /blocked/);
});

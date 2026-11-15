// WebSocket session with the local backend: handshake, audio upload, keep-alive, reconnect.
// Browser objects are injected (WebSocket constructor, timers, clock) so the logic runs
// unchanged in the offscreen document and in Node unit tests.

import {
  FrameRouter,
  MAX_AUDIO_FRAME_BYTES,
  buildConfigUpdate,
  buildHello,
  buildPing,
  buildStop,
  describeClose,
  reconnectDelayMs,
} from "./protocol.js";

const READY_TIMEOUT_MS = 8000;
const PING_INTERVAL_MS = 5000;
// If this much audio is waiting in the socket the backend is not keeping up; drop frames rather
// than let delay build up without bound. ~2 s of 16 kHz 16-bit mono.
const MAX_BUFFERED_BYTES = 64000;

export const CONNECTION_STATE = Object.freeze({
  IDLE: "idle",
  CONNECTING: "connecting",
  READY: "ready",
  WAITING: "waiting", // between reconnect attempts
  FAILED: "failed", //   fatal: will not reconnect until start() is called again
});

/**
 * Events (all optional callbacks in `handlers`):
 *   onState(state, detail)      connection state changed; `detail` is text for the user
 *   onReady(readyMessage)       handshake complete
 *   onMessage(message)          any server JSON message except ready/pong
 *   onAudio({messageId, seq, pcm})  one chunk of translated speech (ArrayBuffer, Int16 LE)
 *   onPing(ms)                  round-trip time of the latest ping
 */
export class BackendConnection {
  constructor({ url, token, targetLang, handlers = {}, WebSocketImpl, timers, now }) {
    this.url = url;
    this.token = token;
    this.targetLang = targetLang;
    this.handlers = handlers;
    this.WebSocketImpl = WebSocketImpl ?? globalThis.WebSocket;
    this.timers = timers ?? { setTimeout: (f, ms) => setTimeout(f, ms), clearTimeout: (id) => clearTimeout(id) };
    this.now = now ?? (() => performance.now());

    this.state = CONNECTION_STATE.IDLE;
    this.ws = null;
    this.router = new FrameRouter();
    this.wanted = false; // true between start() and stop()
    this.attempt = 0; //    consecutive failed connection attempts
    this.lastServerError = null;
    this.framesSent = 0;
    this.framesDropped = 0;
    this._readyTimer = null;
    this._pingTimer = null;
    this._retryTimer = null;
  }

  start() {
    this.wanted = true;
    this.attempt = 0;
    this._open();
  }

  /** Stop for good: tell the backend, close, cancel any pending reconnect. */
  stop() {
    this.wanted = false;
    this._clearTimers();
    const ws = this.ws;
    this.ws = null;
    if (ws) {
      ws.onopen = ws.onmessage = ws.onerror = ws.onclose = null;
      try {
        if (ws.readyState === 1) ws.send(buildStop());
        ws.close(1000);
      } catch {
        /* already closed */
      }
    }
    this._setState(CONNECTION_STATE.IDLE, "");
  }

  get isReady() {
    return this.state === CONNECTION_STATE.READY;
  }

  /** Send one PCM frame (ArrayBuffer). Returns true if it went out, false if it was dropped. */
  sendAudio(pcm) {
    const ws = this.ws;
    if (!this.isReady || !ws || ws.readyState !== 1 || pcm.byteLength === 0 ||
        pcm.byteLength > MAX_AUDIO_FRAME_BYTES || ws.bufferedAmount > MAX_BUFFERED_BYTES) {
      this.framesDropped++;
      return false;
    }
    ws.send(pcm);
    this.framesSent++;
    return true;
  }

  setTargetLang(targetLang) {
    this.targetLang = targetLang; // also used by the hello of any later reconnect
    if (this.isReady && this.ws?.readyState === 1) this.ws.send(buildConfigUpdate(targetLang));
  }

  // -- internals

  _open() {
    this._clearTimers();
    this.router = new FrameRouter();
    this.lastServerError = null;
    this._setState(CONNECTION_STATE.CONNECTING, this.attempt ? `Reconnecting (attempt ${this.attempt + 1})…` : "Connecting to the backend…");
    let ws;
    try {
      ws = new this.WebSocketImpl(this.url);
    } catch (error) {
      this._fail(`Cannot open ${this.url}: ${error.message}`);
      return;
    }
    ws.binaryType = "arraybuffer";
    this.ws = ws;
    ws.onopen = () => {
      ws.send(buildHello(this.token, this.targetLang));
      this._readyTimer = this.timers.setTimeout(() => {
        this.lastServerError = { code: "ready_timeout", message: "no reply to the handshake" };
        ws.close(4000);
      }, READY_TIMEOUT_MS);
    };
    ws.onmessage = (event) => this._onFrame(event.data);
    ws.onerror = () => {}; // always followed by onclose, which carries the code
    ws.onclose = (event) => this._onClose(ws, event.code);
  }

  _onFrame(data) {
    if (typeof data !== "string") {
      const result = this.router.onBinary(data);
      if (result.kind === "audio") this.handlers.onAudio?.(result);
      return;
    }
    const result = this.router.onText(data);
    if (result.kind !== "message") return;
    const message = result.message;
    switch (message.type) {
      case "ready":
        this.timers.clearTimeout(this._readyTimer);
        this.attempt = 0;
        this._setState(CONNECTION_STATE.READY, "");
        this.handlers.onReady?.(message);
        this._schedulePing();
        break;
      case "pong":
        if (typeof message.t === "number") this.handlers.onPing?.(Math.max(0, this.now() - message.t));
        break;
      case "error":
        this.lastServerError = message;
        this.handlers.onMessage?.(message);
        break;
      default:
        this.handlers.onMessage?.(message);
    }
  }

  _schedulePing() {
    this._pingTimer = this.timers.setTimeout(() => {
      if (this.isReady && this.ws?.readyState === 1) {
        this.ws.send(buildPing(this.now()));
        this._schedulePing();
      }
    }, PING_INTERVAL_MS);
  }

  _onClose(ws, code) {
    if (ws !== this.ws) return; // an old socket
    this.ws = null;
    this._clearTimers();
    if (!this.wanted) return;
    const { fatal, text } = describeClose(code, this.lastServerError);
    if (fatal) {
      this._fail(text);
      return;
    }
    this.attempt++;
    const delay = reconnectDelayMs(this.attempt);
    this._setState(CONNECTION_STATE.WAITING, `${text} Retrying in ${Math.round(delay / 1000)} s.`);
    this._retryTimer = this.timers.setTimeout(() => this.wanted && this._open(), delay);
  }

  _fail(text) {
    this.wanted = false;
    this._setState(CONNECTION_STATE.FAILED, text);
  }

  _setState(state, detail) {
    this.state = state;
    this.handlers.onState?.(state, detail);
  }

  _clearTimers() {
    for (const id of [this._readyTimer, this._pingTimer, this._retryTimer]) {
      if (id != null) this.timers.clearTimeout(id);
    }
    this._readyTimer = this._pingTimer = this._retryTimer = null;
  }
}

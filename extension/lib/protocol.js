// Client side of the /ws protocol. The authoritative definition is backend/protocol.py;
// tests/test_extension_static.py checks that the constants below match it.
// Pure logic only (no browser or extension APIs) so it can be unit-tested in Node.

export const PROTOCOL_VERSION = 1;
export const AUDIO_IN_SAMPLE_RATE = 16000;
export const MAX_AUDIO_FRAME_BYTES = 64000;
export const DEFAULT_BACKEND_URL = "ws://127.0.0.1:8765/ws";
export const CLIENT_VERSION = "0.1.0";

export const CLOSE = Object.freeze({
  NORMAL: 1000,
  INTERNAL_ERROR: 1011,
  PROTOCOL_ERROR: 4400,
  UNAUTHORIZED: 4401,
  HELLO_TIMEOUT: 4408,
  TOO_MANY_SESSIONS: 4429,
});

/** Close codes after which reconnecting cannot help until the user changes something. */
const FATAL_CLOSE_CODES = new Set([CLOSE.UNAUTHORIZED, CLOSE.PROTOCOL_ERROR]);

export function buildHello(token, targetLang) {
  return JSON.stringify({
    type: "hello",
    token,
    target_lang: targetLang,
    client_version: CLIENT_VERSION,
    protocol_version: PROTOCOL_VERSION,
    sample_rate: AUDIO_IN_SAMPLE_RATE,
  });
}

export const buildConfigUpdate = (targetLang) => JSON.stringify({ type: "config_update", target_lang: targetLang });
export const buildPing = (t) => JSON.stringify({ type: "ping", t });
export const buildStop = () => JSON.stringify({ type: "stop" });

/**
 * The client token is sent to this URL, so only a backend on this computer is accepted.
 * Returns { ok: true, url } or { ok: false, error }.
 */
export function validateBackendUrl(raw) {
  let url;
  try {
    url = new URL(String(raw || "").trim());
  } catch {
    return { ok: false, error: "Backend URL is not a valid URL (expected ws://127.0.0.1:8765/ws)." };
  }
  if (url.protocol !== "ws:" && url.protocol !== "wss:") {
    return { ok: false, error: "Backend URL must start with ws:// (expected ws://127.0.0.1:8765/ws)." };
  }
  if (!["127.0.0.1", "localhost", "[::1]"].includes(url.hostname)) {
    return { ok: false, error: "Backend URL must point to this computer (127.0.0.1 or localhost)." };
  }
  return { ok: true, url: url.toString() };
}

/** http(s) URL of the backend's /health endpoint for a given ws(s) URL. */
export function healthUrl(wsUrl) {
  const url = new URL(wsUrl);
  url.protocol = url.protocol === "wss:" ? "https:" : "http:";
  url.pathname = "/health";
  url.search = "";
  return url.toString();
}

/** Delay before reconnect attempt n (1-based): 1 s, 2 s, 4 s, 8 s, then 15 s. */
export function reconnectDelayMs(attempt) {
  return Math.min(15000, 1000 * 2 ** Math.max(0, attempt - 1));
}

/**
 * What a closed socket means for the user.
 * `serverError` is the last `error` message received before the close, if any.
 * Returns { fatal, text }. fatal = do not reconnect automatically.
 */
export function describeClose(code, serverError) {
  const detail = serverError && serverError.message ? ` (${serverError.message})` : "";
  if (code === CLOSE.UNAUTHORIZED) {
    if (serverError && serverError.code === "server_token_not_configured") {
      return { fatal: true, text: "The backend has no client token configured. Run `python -m scripts.generate_client_token` and restart it." };
    }
    return { fatal: true, text: "Invalid client token. Paste the token printed by `python -m scripts.generate_client_token --show`." };
  }
  if (code === CLOSE.PROTOCOL_ERROR) return { fatal: true, text: `The backend rejected this extension's messages${detail}. The extension and backend versions may not match.` };
  if (code === CLOSE.TOO_MANY_SESSIONS) return { fatal: false, text: "The backend already has the maximum number of sessions open." };
  if (code === CLOSE.HELLO_TIMEOUT) return { fatal: false, text: "The backend timed out waiting for the handshake." };
  if (code === CLOSE.INTERNAL_ERROR) return { fatal: false, text: `The backend hit an internal error${detail}.` };
  if (code === CLOSE.NORMAL) return { fatal: false, text: "Disconnected." };
  // 1006 = closed without a close frame: backend not running, crashed, or the Origin was refused.
  return { fatal: false, text: "Cannot reach the backend. Is it running? Start it with `uvicorn backend.main:app --host 127.0.0.1 --port 8765`." };
}

export const isFatalClose = (code) => FATAL_CLOSE_CODES.has(code);

/**
 * Pairs each binary audio frame with the `audio_chunk` announcement that precedes it and turns
 * the stream of WebSocket frames into typed events. Feed it every frame in arrival order.
 *
 *   router.onText(string)  → { kind: "message", message } | { kind: "invalid", reason }
 *   router.onBinary(buf)   → { kind: "audio", messageId, seq, pcm } | { kind: "invalid", reason }
 */
export class FrameRouter {
  constructor() {
    this.pendingChunk = null;
  }

  onText(text) {
    let message;
    try {
      message = JSON.parse(text);
    } catch {
      return { kind: "invalid", reason: "server sent text that is not JSON" };
    }
    if (!message || typeof message.type !== "string") {
      return { kind: "invalid", reason: "server message has no type" };
    }
    if (this.pendingChunk) {
      // An announcement must be followed immediately by its binary frame.
      this.pendingChunk = null;
      if (message.type !== "audio_chunk") {
        return { kind: "invalid", reason: "audio_chunk was not followed by its audio frame" };
      }
    }
    if (message.type === "audio_chunk") {
      this.pendingChunk = message;
    }
    return { kind: "message", message };
  }

  onBinary(buffer) {
    const chunk = this.pendingChunk;
    this.pendingChunk = null;
    if (!chunk) return { kind: "invalid", reason: "audio frame arrived without an audio_chunk announcement" };
    if (buffer.byteLength !== chunk.byte_length) {
      return { kind: "invalid", reason: `audio frame is ${buffer.byteLength} bytes, announcement said ${chunk.byte_length}` };
    }
    return { kind: "audio", messageId: chunk.message_id, seq: chunk.seq, pcm: buffer };
  }
}

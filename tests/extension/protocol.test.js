// Unit tests for the client side of the /ws protocol and the settings helpers.
import assert from "node:assert/strict";
import { test } from "node:test";

import { LANGUAGES, languageName } from "../../extension/lib/languages.js";
import {
  CLOSE,
  FrameRouter,
  buildConfigUpdate,
  buildHello,
  buildPing,
  buildStop,
  describeClose,
  healthUrl,
  isFatalClose,
  reconnectDelayMs,
  validateBackendUrl,
} from "../../extension/lib/protocol.js";
import { AUDIO_MODES, DEFAULT_SETTINGS, normaliseSettings, originalGain } from "../../extension/lib/settings.js";

test("hello carries exactly the fields the backend validates", () => {
  assert.deepEqual(JSON.parse(buildHello("tok", "kn-IN")), {
    type: "hello",
    token: "tok",
    target_lang: "kn-IN",
    client_version: "0.1.0",
    protocol_version: 1,
    sample_rate: 16000,
  });
  assert.deepEqual(JSON.parse(buildConfigUpdate("ta-IN")), { type: "config_update", target_lang: "ta-IN" });
  assert.deepEqual(JSON.parse(buildPing(12.5)), { type: "ping", t: 12.5 });
  assert.deepEqual(JSON.parse(buildStop()), { type: "stop" });
});

test("only a backend on this computer is accepted", () => {
  for (const good of ["ws://127.0.0.1:8765/ws", " ws://localhost:8765/ws ", "ws://[::1]:8765/ws", "wss://localhost/ws"]) {
    assert.equal(validateBackendUrl(good).ok, true, good);
  }
  for (const bad of ["", "not a url", "http://127.0.0.1:8765/ws", "ws://example.com/ws", "ws://192.168.1.5:8765/ws", "ws://127.0.0.1.evil.com/ws"]) {
    const result = validateBackendUrl(bad);
    assert.equal(result.ok, false, bad);
    assert.ok(result.error.length > 10);
  }
  assert.equal(validateBackendUrl("ws://127.0.0.1:8765/ws").url, "ws://127.0.0.1:8765/ws");
  assert.equal(healthUrl("ws://127.0.0.1:8765/ws?x=1"), "http://127.0.0.1:8765/health");
});

test("reconnect backoff grows and is capped", () => {
  assert.deepEqual([1, 2, 3, 4, 5, 6, 20].map(reconnectDelayMs), [1000, 2000, 4000, 8000, 15000, 15000, 15000]);
});

test("close codes become actionable messages", () => {
  const badToken = describeClose(CLOSE.UNAUTHORIZED, { code: "unauthorized", message: "invalid client token" });
  assert.equal(badToken.fatal, true);
  assert.match(badToken.text, /Invalid client token/);
  const noServerToken = describeClose(CLOSE.UNAUTHORIZED, { code: "server_token_not_configured" });
  assert.match(noServerToken.text, /generate_client_token/);
  const down = describeClose(1006, null);
  assert.equal(down.fatal, false);
  assert.match(down.text, /Is it running\?/);
  assert.equal(describeClose(CLOSE.TOO_MANY_SESSIONS).fatal, false);
  assert.equal(describeClose(CLOSE.PROTOCOL_ERROR, { message: "sample_rate must be 16000" }).fatal, true);
  assert.match(describeClose(CLOSE.INTERNAL_ERROR, { message: "boom" }).text, /boom/);
  assert.equal(isFatalClose(4401), true);
  assert.equal(isFatalClose(1006), false);
});

test("router pairs each audio frame with its announcement", () => {
  const router = new FrameRouter();
  const text = (obj) => router.onText(JSON.stringify(obj));
  assert.equal(text({ type: "transcript_final", message_id: "m1", text: "x" }).kind, "message");
  assert.equal(text({ type: "audio_start", message_id: "m1", sample_rate: 24000 }).kind, "message");
  assert.equal(text({ type: "audio_chunk", message_id: "m1", seq: 0, byte_length: 4 }).kind, "message");
  const first = router.onBinary(new ArrayBuffer(4));
  assert.deepEqual({ kind: first.kind, messageId: first.messageId, seq: first.seq, bytes: first.pcm.byteLength },
    { kind: "audio", messageId: "m1", seq: 0, bytes: 4 });
  text({ type: "audio_chunk", message_id: "m1", seq: 1, byte_length: 2 });
  assert.equal(router.onBinary(new ArrayBuffer(2)).seq, 1);
  assert.equal(text({ type: "audio_end", message_id: "m1" }).kind, "message");
});

test("router rejects frames that break the pairing rule", () => {
  const router = new FrameRouter();
  assert.match(router.onBinary(new ArrayBuffer(4)).reason, /without an audio_chunk/);
  router.onText(JSON.stringify({ type: "audio_chunk", message_id: "m", seq: 0, byte_length: 4 }));
  assert.match(router.onBinary(new ArrayBuffer(6)).reason, /6 bytes, announcement said 4/);
  router.onText(JSON.stringify({ type: "audio_chunk", message_id: "m", seq: 1, byte_length: 4 }));
  assert.match(router.onText(JSON.stringify({ type: "status", code: "x" })).reason, /not followed/);
  assert.match(router.onBinary(new ArrayBuffer(4)).reason, /without an audio_chunk/); // pairing was reset
  assert.equal(router.onText("not json").kind, "invalid");
  assert.equal(router.onText("[]").kind, "invalid");
  assert.equal(router.onText('{"no":"type"}').kind, "invalid");
});

test("languages are the ten supported codes, English first", () => {
  assert.equal(LANGUAGES.length, 10);
  assert.equal(LANGUAGES[0].code, "en-IN");
  assert.equal(new Set(LANGUAGES.map((l) => l.code)).size, 10);
  assert.ok(LANGUAGES.every((l) => /^[a-z]{2}-IN$/.test(l.code)));
  assert.equal(languageName("te-IN"), "Telugu");
  assert.equal(languageName("xx-XX"), "xx-XX");
});

test("settings are normalised and never trust stored junk", () => {
  assert.deepEqual(normaliseSettings(undefined), { ...DEFAULT_SETTINGS });
  const fixed = normaliseSettings({ targetLang: "fr-FR", audioMode: "loud", token: "  abc  ", consentAccepted: "yes", extra: 1 });
  assert.equal(fixed.targetLang, "en-IN");
  assert.equal(fixed.audioMode, AUDIO_MODES.PASSTHROUGH);
  assert.equal(fixed.token, "abc");
  assert.equal(fixed.consentAccepted, false); // only a real `true` counts as consent
  assert.equal(normaliseSettings({ consentAccepted: true, targetLang: "kn-IN" }).targetLang, "kn-IN");
});

test("original-audio gain follows the selected mode", () => {
  assert.equal(originalGain(AUDIO_MODES.PASSTHROUGH, true), 1);
  assert.equal(originalGain(AUDIO_MODES.MUTE, false), 0);
  assert.equal(originalGain(AUDIO_MODES.DUCK, false), 1);
  assert.equal(originalGain(AUDIO_MODES.DUCK, true), 0.25);
});

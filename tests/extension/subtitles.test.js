// Unit tests for the overlay's view logic (extension/lib/subtitles.js) and the history helper.
import assert from "node:assert/strict";
import { test } from "node:test";

import { HISTORY_LIMIT, appendHistory } from "../../extension/lib/settings.js";
import { EMPTY_VIEW, SubtitleTracker, displayDurationMs } from "../../extension/lib/subtitles.js";

const final = (id, text, lang = "hi-IN") => ({ type: "transcript_final", message_id: id, text, detected_lang: lang });
const translated = (id, text, extra = {}) => ({ type: "translation", message_id: id, text, source_lang: "hi-IN", target_lang: "en-IN", ...extra });

test("original appears first as pending, then its translation fills in", () => {
  const tracker = new SubtitleTracker();
  let result = tracker.handle(final("m1", "नमस्ते"));
  assert.equal(result.changed, true);
  assert.equal(result.historyEntry, null);
  assert.deepEqual(
    { id: result.view.messageId, original: result.view.original, lang: result.view.originalLang, translation: result.view.translation, pending: result.view.pending },
    { id: "m1", original: "नमस्ते", lang: "hi-IN", translation: "", pending: true },
  );
  result = tracker.handle(translated("m1", "Hello"));
  assert.equal(result.view.translation, "Hello");
  assert.equal(result.view.original, "नमस्ते");
  assert.equal(result.view.pending, false);
  assert.deepEqual(result.historyEntry, {
    messageId: "m1", original: "नमस्ते", originalLang: "hi-IN", translation: "Hello", targetLang: "en-IN", isMock: false, passthrough: false,
  });
});

test("a late translation is shown with its own original, not the newer one", () => {
  const tracker = new SubtitleTracker();
  tracker.handle(final("m1", "पहला"));
  tracker.handle(final("m2", "दूसरा")); // next sentence recognised before m1 was translated
  assert.equal(tracker.view.messageId, "m2");
  const first = tracker.handle(translated("m1", "First"));
  assert.deepEqual([first.view.messageId, first.view.original, first.view.translation], ["m1", "पहला", "First"]);
  const second = tracker.handle(translated("m2", "Second"));
  assert.deepEqual([second.view.messageId, second.view.original, second.view.translation], ["m2", "दूसरा", "Second"]);
  assert.equal(second.historyEntry.original, "दूसरा");
});

test("mock, same-language and warning flags reach the view and the history", () => {
  const tracker = new SubtitleTracker();
  tracker.handle(final("m1", "Hello", "en-IN"));
  const result = tracker.handle(translated("m1", "Hello", { passthrough: true, is_mock: true, warnings: ["mixed_script"], source_lang: "en-IN" }));
  assert.equal(result.view.passthrough, true);
  assert.equal(result.view.isMock, true);
  assert.deepEqual(result.view.warnings, ["mixed_script"]);
  assert.equal(result.historyEntry.passthrough, true);
  assert.equal(result.historyEntry.isMock, true);
});

test("translation without a known original still displays", () => {
  const result = new SubtitleTracker().handle(translated("m9", "Hello"));
  assert.deepEqual([result.view.original, result.view.originalLang, result.view.translation], ["", "hi-IN", "Hello"]);
});

test("speech state and notices change the view without touching the text", () => {
  const tracker = new SubtitleTracker();
  tracker.handle(final("m1", "नमस्ते"));
  assert.equal(tracker.handle({ type: "speech_state", state: "speech" }).changed, true);
  assert.equal(tracker.handle({ type: "speech_state", state: "speech" }).changed, false); // no redraw for repeats
  assert.equal(tracker.view.speech, "speech");
  assert.equal(tracker.view.original, "नमस्ते");
  assert.equal(tracker.handle({ type: "speech_state", state: "idle" }).view.speech, "idle");
  assert.equal(tracker.setNotice("Reconnecting to the backend…").changed, true);
  assert.equal(tracker.setNotice("Reconnecting to the backend…").changed, false);
  // notice and speech state survive the next subtitle
  tracker.handle({ type: "speech_state", state: "speech" });
  const next = tracker.handle(final("m2", "फिर"));
  assert.deepEqual([next.view.notice, next.view.speech], ["Reconnecting to the backend…", "speech"]);
  assert.equal(tracker.setNotice("").view.notice, "");
});

test("an utterance whose translation failed stops showing as pending", () => {
  const tracker = new SubtitleTracker();
  tracker.handle(final("m1", "नमस्ते"));
  const failed = tracker.handle({ type: "error", code: "translation_failed", message_id: "m1", message: "x" });
  assert.equal(failed.changed, true);
  assert.equal(failed.view.pending, false);
  assert.equal(failed.view.original, "नमस्ते");
  assert.equal(tracker.handle({ type: "error", code: "stt_error", message: "x" }).changed, false);
});

test("unrelated messages change nothing; old utterances are forgotten", () => {
  const tracker = new SubtitleTracker();
  for (const type of ["audio_start", "audio_chunk", "audio_end", "metrics", "status", "pong"]) {
    assert.equal(tracker.handle({ type, message_id: "m1" }).changed, false);
  }
  assert.deepEqual(tracker.view, { ...EMPTY_VIEW });
  assert.equal(tracker.handle(null).changed, false);
  for (let i = 0; i < 30; i++) tracker.handle(final(`m${i}`, `text ${i}`));
  assert.equal(tracker.utterances.size, 20);
  assert.equal(tracker.handle(translated("m0", "old")).view.original, ""); // m0 was dropped
});

test("subtitles stay longer the longer they are, within limits", () => {
  assert.equal(displayDurationMs({ translation: "Hi" }), 4000);
  assert.equal(displayDurationMs({ translation: "x".repeat(60) }), 6100);
  assert.equal(displayDurationMs({ translation: "x".repeat(1000) }), 12000);
  assert.equal(displayDurationMs({ translation: "", original: "x".repeat(60) }), 6100);
});

test("history keeps the newest entries up to the limit", () => {
  let history = appendHistory(undefined, { n: 0 });
  assert.deepEqual(history, [{ n: 0 }]);
  for (let n = 1; n <= HISTORY_LIMIT + 5; n++) history = appendHistory(history, { n });
  assert.equal(history.length, HISTORY_LIMIT);
  assert.equal(history[0].n, 6);
  assert.equal(history.at(-1).n, HISTORY_LIMIT + 5);
  assert.deepEqual(appendHistory("corrupt", { n: 1 }), [{ n: 1 }]);
});

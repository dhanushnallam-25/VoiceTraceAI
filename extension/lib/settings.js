// Settings shape, defaults and the messages passed between popup, service worker, offscreen
// document and content script. Kept in one place so the contexts cannot drift apart.
// (content.js is injected as a classic script and cannot import this file; the two message
// names it uses are repeated there and checked by tests/test_extension.py.)

import { DEFAULT_TARGET_LANGUAGE, LANGUAGES } from "./languages.js";
import { DEFAULT_BACKEND_URL } from "./protocol.js";

export const AUDIO_MODES = Object.freeze({
  PASSTHROUGH: "passthrough", // original call audio at full volume
  DUCK: "duck", //               original lowered while translated speech plays
  MUTE: "mute", //               original silenced; only translated speech is heard
});

export const DUCKED_GAIN = 0.15;
export const DUCK_RAMP_S = 0.08; // time constant of the fade down / back up

export const DEFAULT_SETTINGS = Object.freeze({
  consentAccepted: false,
  targetLang: DEFAULT_TARGET_LANGUAGE,
  audioMode: AUDIO_MODES.DUCK,
  backendUrl: DEFAULT_BACKEND_URL,
  token: "",
  translationVolume: 1, //   0..1
  translationMuted: false, // subtitles only
});

export const SETTINGS_KEY = "settings"; // chrome.storage.local
export const STATE_KEY = "captureState"; // chrome.storage.session
export const HISTORY_KEY = "history"; //   chrome.storage.session
export const HISTORY_LIMIT = 50;

/** Fill in defaults and drop anything unknown or invalid. */
export function normaliseSettings(stored) {
  const s = { ...DEFAULT_SETTINGS, ...(stored || {}) };
  if (!LANGUAGES.some((l) => l.code === s.targetLang)) s.targetLang = DEFAULT_SETTINGS.targetLang;
  if (!Object.values(AUDIO_MODES).includes(s.audioMode)) s.audioMode = DEFAULT_SETTINGS.audioMode;
  s.backendUrl = String(s.backendUrl || DEFAULT_SETTINGS.backendUrl).trim();
  s.token = String(s.token || "").trim();
  s.consentAccepted = s.consentAccepted === true;
  const volume = Number(s.translationVolume);
  s.translationVolume = Number.isFinite(volume) ? Math.max(0, Math.min(1, volume)) : DEFAULT_SETTINGS.translationVolume;
  s.translationMuted = s.translationMuted === true;
  return s;
}

/**
 * Gain for the original tab audio.
 * `translationAudible` = translated speech is playing right now and is not muted.
 */
export function originalGain(audioMode, translationAudible = false) {
  if (audioMode === AUDIO_MODES.MUTE) return 0;
  if (audioMode === AUDIO_MODES.DUCK && translationAudible) return DUCKED_GAIN;
  return 1;
}

/** Append to the history, newest last, keeping at most HISTORY_LIMIT entries. */
export function appendHistory(history, entry) {
  const next = [...(Array.isArray(history) ? history : []), entry];
  return next.slice(-HISTORY_LIMIT);
}

export const STATUS = Object.freeze({
  DISCONNECTED: "disconnected",
  CONNECTING: "connecting",
  LISTENING: "listening",
  ERROR: "error",
});

export const IDLE_STATE = Object.freeze({
  status: STATUS.DISCONNECTED,
  detail: "",
  capturing: false,
  tabId: null,
  tabTitle: "",
  sessionId: null,
  providers: null,
  pipeline: null, // "pipeline_ready" | "transport_only" | null
  framesSent: 0,
  framesDropped: 0,
  inputLevel: 0,
  pingMs: null,
  transcripts: 0,
  translations: 0,
  audioBytesReceived: 0,
  speaking: false, //     translated speech is playing
  queuedSeconds: 0, //    translated speech waiting to be played
  lastOriginal: "",
  lastOriginalLang: "",
  lastTranslation: "",
  reconnectAttempt: 0,
});

// Message types (chrome.runtime.sendMessage / chrome.tabs.sendMessage)
export const MSG = Object.freeze({
  // popup → service worker
  START: "vt:start",
  STOP: "vt:stop",
  SETTINGS_CHANGED: "vt:settings-changed",
  CLEAR_HISTORY: "vt:clear-history",
  // service worker → offscreen document
  OFFSCREEN_START: "vt:offscreen:start",
  OFFSCREEN_STOP: "vt:offscreen:stop",
  OFFSCREEN_UPDATE: "vt:offscreen:update",
  // offscreen document → service worker
  OFFSCREEN_STATE: "vt:offscreen:state",
  OFFSCREEN_SUBTITLE: "vt:offscreen:subtitle",
  // service worker → content script in the captured tab
  OVERLAY_UPDATE: "vt:overlay:update",
  OVERLAY_REMOVE: "vt:overlay:remove",
});

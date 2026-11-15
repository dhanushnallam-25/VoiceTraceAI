// Service worker: owns the tab-capture permission flow and the offscreen document, relays
// settings to it, mirrors its state into chrome.storage.session for the popup, keeps the
// subtitle history, and forwards subtitles to the overlay in the captured tab. It keeps no state
// in memory that it cannot rebuild, because Chrome may stop it at any time.

import { validateBackendUrl } from "./lib/protocol.js";
import {
  HISTORY_KEY,
  IDLE_STATE,
  MSG,
  SETTINGS_KEY,
  STATE_KEY,
  STATUS,
  appendHistory,
  normaliseSettings,
} from "./lib/settings.js";

const OFFSCREEN_URL = "offscreen.html";
const OVERLAY_SCRIPT = "content.js";

async function getSettings() {
  const stored = await chrome.storage.local.get(SETTINGS_KEY);
  return normaliseSettings(stored[SETTINGS_KEY]);
}

async function getState() {
  const stored = await chrome.storage.session.get(STATE_KEY);
  return { ...IDLE_STATE, ...(stored[STATE_KEY] || {}) };
}

const setState = (state) => chrome.storage.session.set({ [STATE_KEY]: state });

async function hasOffscreenDocument() {
  const contexts = await chrome.runtime.getContexts({
    contextTypes: ["OFFSCREEN_DOCUMENT"],
    documentUrls: [chrome.runtime.getURL(OFFSCREEN_URL)],
  });
  return contexts.length > 0;
}

async function ensureOffscreenDocument() {
  if (await hasOffscreenDocument()) return;
  await chrome.offscreen.createDocument({
    url: OFFSCREEN_URL,
    reasons: ["USER_MEDIA", "AUDIO_PLAYBACK"],
    justification: "Capture the call tab's audio for live translation and play the translated speech.",
  });
}

async function closeOffscreenDocument() {
  if (await hasOffscreenDocument()) await chrome.offscreen.closeDocument().catch(() => {});
}

// -- overlay in the captured tab

/**
 * Put the subtitle overlay into the tab. Works on any tab the user started translation on
 * (activeTab) and on Google Meet at any time (host permission). Returns false when Chrome does
 * not allow it — translation still works, subtitles then only show in the popup.
 */
async function injectOverlay(tabId) {
  try {
    await chrome.scripting.executeScript({ target: { tabId }, files: [OVERLAY_SCRIPT] });
    return true;
  } catch {
    return false;
  }
}

async function sendToOverlay(tabId, message) {
  if (tabId == null) return;
  try {
    await chrome.tabs.sendMessage(tabId, message);
  } catch {
    // No overlay there (page reloaded, or injection was not allowed): try once to put it back.
    if (message.type === MSG.OVERLAY_UPDATE && (await injectOverlay(tabId))) {
      await chrome.tabs.sendMessage(tabId, message).catch(() => {});
    }
  }
}

function overlayStatus(state) {
  return { status: state.status, mock: Boolean(state.providers?.mock) };
}

// -- capture lifecycle

async function fail(detail) {
  await setState({ ...IDLE_STATE, status: STATUS.ERROR, detail });
  return { ok: false, error: detail };
}

async function startCapture(tabId) {
  const settings = await getSettings();
  if (!settings.consentAccepted) return fail("Accept the audio processing notice first.");
  if (!settings.token) return fail("Enter the client token (run `python -m scripts.generate_client_token --show`).");
  const url = validateBackendUrl(settings.backendUrl);
  if (!url.ok) return fail(url.error);

  let tab;
  try {
    tab = await chrome.tabs.get(tabId);
  } catch {
    return fail("That tab no longer exists.");
  }

  const previous = await getState();
  if (previous.capturing && previous.tabId != null && previous.tabId !== tabId) {
    await sendToOverlay(previous.tabId, { type: MSG.OVERLAY_REMOVE });
  }

  await setState({ ...IDLE_STATE, status: STATUS.CONNECTING, detail: "Starting…", tabId, tabTitle: tab.title || "" });
  let streamId;
  try {
    // Allowed because the user just opened this extension's popup on that tab (activeTab).
    streamId = await chrome.tabCapture.getMediaStreamId({ targetTabId: tabId });
  } catch (error) {
    return fail(`Chrome refused to capture this tab: ${error.message}. Open the popup on the call tab and press Start again.`);
  }

  try {
    await ensureOffscreenDocument();
    await chrome.runtime.sendMessage({
      type: MSG.OFFSCREEN_START,
      streamId,
      tabId,
      tabTitle: tab.title || "",
      settings: { ...settings, backendUrl: url.url },
    });
  } catch (error) {
    await closeOffscreenDocument();
    return fail(`Could not start the audio engine: ${error.message}`);
  }

  if (await injectOverlay(tabId)) {
    await sendToOverlay(tabId, { type: MSG.OVERLAY_UPDATE, reset: true, view: null, ...overlayStatus(await getState()) });
  }
  return { ok: true };
}

async function stopCapture(finalState) {
  const state = await getState();
  if (await hasOffscreenDocument()) {
    await chrome.runtime.sendMessage({ type: MSG.OFFSCREEN_STOP }).catch(() => {});
    await closeOffscreenDocument();
  }
  await sendToOverlay(state.tabId, { type: MSG.OVERLAY_REMOVE });
  await setState(finalState || { ...IDLE_STATE });
  return { ok: true };
}

chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
  switch (message?.type) {
    case MSG.START:
      startCapture(message.tabId).then(sendResponse);
      return true;
    case MSG.STOP:
      stopCapture().then(sendResponse);
      return true;
    case MSG.SETTINGS_CHANGED:
      (async () => {
        if (await hasOffscreenDocument()) {
          await chrome.runtime.sendMessage({ type: MSG.OFFSCREEN_UPDATE, settings: await getSettings() }).catch(() => {});
        }
        sendResponse({ ok: true });
      })();
      return true;
    case MSG.CLEAR_HISTORY:
      chrome.storage.session.set({ [HISTORY_KEY]: [] }).then(() => sendResponse({ ok: true }));
      return true;
    case MSG.OFFSCREEN_STATE:
      (async () => {
        const previous = await getState();
        await setState(message.state);
        if (!message.state.capturing) {
          // Capture ended on its own (tab closed, fatal error): clean up everything.
          await closeOffscreenDocument();
          await sendToOverlay(previous.tabId, { type: MSG.OVERLAY_REMOVE });
        } else if (previous.status !== message.state.status || Boolean(previous.providers?.mock) !== Boolean(message.state.providers?.mock)) {
          await sendToOverlay(message.state.tabId, { type: MSG.OVERLAY_UPDATE, ...overlayStatus(message.state) });
        }
        sendResponse({ ok: true });
      })();
      return true;
    case MSG.OFFSCREEN_SUBTITLE:
      (async () => {
        const state = await getState();
        if (message.historyEntry) {
          const stored = await chrome.storage.session.get(HISTORY_KEY);
          const entry = { ...message.historyEntry, at: Date.now() };
          await chrome.storage.session.set({ [HISTORY_KEY]: appendHistory(stored[HISTORY_KEY], entry) });
        }
        if (state.capturing) {
          await sendToOverlay(state.tabId, { type: MSG.OVERLAY_UPDATE, view: message.view, ...overlayStatus(state) });
        }
        sendResponse({ ok: true });
      })();
      return true;
    default:
      return false;
  }
});

// The captured tab was closed: stop instead of leaving a dead session behind.
chrome.tabs.onRemoved.addListener(async (tabId) => {
  const state = await getState();
  if (state.capturing && state.tabId === tabId) {
    await stopCapture({ ...IDLE_STATE, detail: "The captured tab was closed." });
  }
});

// The captured tab reloaded or navigated: its overlay is gone, so put it back if we may.
chrome.tabs.onUpdated.addListener(async (tabId, changeInfo) => {
  if (changeInfo.status !== "complete") return;
  const state = await getState();
  if (state.capturing && state.tabId === tabId && (await injectOverlay(tabId))) {
    await sendToOverlay(tabId, { type: MSG.OVERLAY_UPDATE, reset: true, view: null, ...overlayStatus(state) });
  }
});

// Fresh browser start or extension reload: nothing is being captured any more.
chrome.runtime.onStartup.addListener(() => setState({ ...IDLE_STATE }));
chrome.runtime.onInstalled.addListener(async () => {
  await closeOffscreenDocument();
  await setState({ ...IDLE_STATE });
});

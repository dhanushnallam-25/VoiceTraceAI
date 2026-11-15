// Popup: consent, settings, status and history. It holds no capture state of its own — it reads
// what the service worker mirrors into chrome.storage.session and redraws when that changes, so
// closing and reopening the popup never interrupts a running translation.

import { LANGUAGES, languageName } from "./lib/languages.js";
import { validateBackendUrl } from "./lib/protocol.js";
import {
  AUDIO_MODES,
  HISTORY_KEY,
  IDLE_STATE,
  MSG,
  SETTINGS_KEY,
  STATE_KEY,
  STATUS,
  normaliseSettings,
} from "./lib/settings.js";

const $ = (id) => document.getElementById(id);
const FRAME_SECONDS = 512 / 16000;

const STATUS_LABEL = {
  [STATUS.DISCONNECTED]: "Disconnected",
  [STATUS.CONNECTING]: "Connecting",
  [STATUS.LISTENING]: "Listening",
  [STATUS.ERROR]: "Error",
};

const AUDIO_MODE_NOTE = {
  [AUDIO_MODES.PASSTHROUGH]: "The call stays at full volume; the translation plays on top of it.",
  [AUDIO_MODES.DUCK]: "The call drops to a quiet level while the translation is speaking, then comes back.",
  [AUDIO_MODES.MUTE]: "The call is silent while translation is on; you hear only the translated voice.",
};

let settings = normaliseSettings(null);
let state = { ...IDLE_STATE };
let history = [];
let activeTab = null;

async function saveSettings(patch) {
  settings = normaliseSettings({ ...settings, ...patch });
  await chrome.storage.local.set({ [SETTINGS_KEY]: settings });
  chrome.runtime.sendMessage({ type: MSG.SETTINGS_CHANGED }).catch(() => {});
}

function settingsProblem() {
  const url = validateBackendUrl(settings.backendUrl);
  if (!url.ok) return url.error;
  if (!settings.token) return "Enter the client token under Connection. Get it with: python -m scripts.generate_client_token --show";
  return "";
}

function renderHistory() {
  const list = $("history-list");
  list.replaceChildren();
  $("history-count").textContent = String(history.length);
  $("history-empty").hidden = history.length > 0;
  $("history-clear").hidden = history.length === 0;
  for (const entry of [...history].reverse()) {
    const item = document.createElement("li");
    const meta = document.createElement("div");
    meta.className = "muted small";
    const time = new Date(entry.at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
    meta.textContent = `${time} · ${languageName(entry.originalLang)} → ${languageName(entry.targetLang)}` +
      (entry.isMock ? " · MOCK" : "") + (entry.passthrough ? " · same language" : "");
    const translated = document.createElement("div");
    translated.className = "sub translated";
    translated.textContent = entry.translation;
    item.append(meta, translated);
    if (entry.original && !entry.passthrough) {
      const original = document.createElement("div");
      original.className = "sub original";
      original.textContent = entry.original;
      item.append(original);
    }
    list.append(item);
  }
}

function render() {
  $("consent").hidden = settings.consentAccepted;
  $("controls").hidden = !settings.consentAccepted;
  if (!settings.consentAccepted) {
    $("status-badge").dataset.status = STATUS.DISCONNECTED;
    $("status-badge").textContent = "Not started";
    return;
  }

  const running = state.capturing || state.status === STATUS.CONNECTING || state.status === STATUS.LISTENING;
  const badge = $("status-badge");
  badge.dataset.status = state.status;
  badge.textContent = STATUS_LABEL[state.status] ?? state.status;

  const toggle = $("toggle");
  toggle.textContent = running ? "Stop translation" : "Start translation";
  toggle.dataset.running = String(running);
  const problem = running ? "" : settingsProblem();
  toggle.disabled = !running && (Boolean(problem) || !activeTab);

  $("tab-line").textContent = running
    ? `Capturing: ${state.tabTitle || "tab"}`
    : activeTab
      ? `Will capture this tab: ${activeTab.title || activeTab.url || ""}`
      : "Open the popup on the tab that has the call.";

  const detail = $("detail");
  const text = state.detail || problem;
  detail.hidden = !text;
  detail.textContent = text;
  detail.dataset.tone = state.status === STATUS.ERROR || (!running && problem) ? "error" : "info";

  $("audio-mode-note").textContent = AUDIO_MODE_NOTE[settings.audioMode];
  $("volume-value").textContent = settings.translationMuted ? "muted" : `${Math.round(settings.translationVolume * 100)}%`;
  $("volume").disabled = settings.translationMuted;

  $("live").hidden = !running;
  if (running) {
    $("level").style.width = `${Math.min(100, Math.round(Math.sqrt(state.inputLevel || 0) * 140))}%`;
    $("stat-frames").textContent = `${(state.framesSent * FRAME_SECONDS).toFixed(1)} s` +
      (state.framesDropped ? ` (${state.framesDropped} dropped)` : "");
    $("stat-ping").textContent = state.pingMs == null ? "–" : `${state.pingMs} ms`;
    $("stat-subs").textContent = `${state.transcripts} / ${state.translations}`;
    $("stat-audio").textContent = state.speaking
      ? `speaking${state.queuedSeconds >= 0.5 ? ` · ${state.queuedSeconds.toFixed(1)} s queued` : ""}`
      : "idle";
    const providers = state.providers;
    $("pipeline-note").textContent = !providers
      ? ""
      : state.pipeline === "transport_only"
        ? "The backend is not processing audio (its API keys are missing)."
        : `${providers.mock ? "MOCK translation active · " : ""}Speech: ${providers.stt} · Translation: ${providers.translation} · Voice: ${providers.tts}`;
    $("last").hidden = !state.lastOriginal;
    $("last-lang").textContent = languageName(state.lastOriginalLang);
    $("last-original").textContent = state.lastOriginal;
    $("last-translation").textContent = state.lastTranslation;
  }
}

async function init() {
  for (const { code, name } of LANGUAGES) {
    $("target-lang").append(new Option(`${name} (${code})`, code));
  }

  const [local, session, tabs] = await Promise.all([
    chrome.storage.local.get(SETTINGS_KEY),
    chrome.storage.session.get([STATE_KEY, HISTORY_KEY]),
    chrome.tabs.query({ active: true, currentWindow: true }),
  ]);
  settings = normaliseSettings(local[SETTINGS_KEY]);
  state = { ...IDLE_STATE, ...(session[STATE_KEY] || {}) };
  history = session[HISTORY_KEY] || [];
  activeTab = tabs[0] ?? null;

  $("target-lang").value = settings.targetLang;
  $("audio-mode").value = settings.audioMode;
  $("backend-url").value = settings.backendUrl;
  $("token").value = settings.token;
  $("volume").value = String(Math.round(settings.translationVolume * 100));
  $("mute-translation").checked = settings.translationMuted;

  $("consent-check").addEventListener("change", (e) => { $("consent-accept").disabled = !e.target.checked; });
  $("consent-accept").addEventListener("click", async () => { await saveSettings({ consentAccepted: true }); render(); });

  $("target-lang").addEventListener("change", async (e) => { await saveSettings({ targetLang: e.target.value }); render(); });
  $("audio-mode").addEventListener("change", async (e) => { await saveSettings({ audioMode: e.target.value }); render(); });
  $("backend-url").addEventListener("change", async (e) => { await saveSettings({ backendUrl: e.target.value }); render(); });
  $("token").addEventListener("change", async (e) => { await saveSettings({ token: e.target.value }); render(); });
  $("volume").addEventListener("input", async (e) => { await saveSettings({ translationVolume: Number(e.target.value) / 100 }); render(); });
  $("mute-translation").addEventListener("change", async (e) => { await saveSettings({ translationMuted: e.target.checked }); render(); });
  $("history-clear").addEventListener("click", () => chrome.runtime.sendMessage({ type: MSG.CLEAR_HISTORY }).catch(() => {}));

  $("toggle").addEventListener("click", async () => {
    const running = $("toggle").dataset.running === "true";
    $("toggle").disabled = true;
    if (running) {
      await chrome.runtime.sendMessage({ type: MSG.STOP });
    } else if (activeTab) {
      await chrome.runtime.sendMessage({ type: MSG.START, tabId: activeTab.id });
    }
    // The state change normally arrives through chrome.storage.onChanged below; redraw anyway
    // so the button is never left disabled if nothing changed.
    render();
  });

  chrome.storage.onChanged.addListener((changes, area) => {
    if (area !== "session") return;
    if (changes[STATE_KEY]) {
      state = { ...IDLE_STATE, ...(changes[STATE_KEY].newValue || {}) };
      render();
    }
    if (changes[HISTORY_KEY]) {
      history = changes[HISTORY_KEY].newValue || [];
      renderHistory();
    }
  });

  render();
  renderHistory();
}

init();

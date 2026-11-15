// Offscreen document: the only place in a Manifest V3 extension that can hold a tab-capture
// MediaStream, AudioContexts and a long-lived WebSocket. It can use chrome.runtime only, so it
// receives its settings from the service worker and reports state and subtitles back to it.
//
//   captured tab audio ─┬─► gain (duck / mute) ─► speakers        (the call stays audible)
//                       └─► pcm-worklet ─► 16 kHz Int16 frames ─► WebSocket ─► backend
//   backend ─► translated speech (24 kHz Int16) ─► SpeechPlayer queue ─► speakers
//   backend ─► transcripts + translations ─► SubtitleTracker ─► service worker ─► page overlay
//
// The translated speech is played from this document, never inside the captured tab, so it is
// not captured again and cannot feed back into the translation.

import { BackendConnection, CONNECTION_STATE } from "./lib/connection.js";
import { SpeechPlayer } from "./lib/player.js";
import { DUCK_RAMP_S, IDLE_STATE, MSG, STATUS, originalGain } from "./lib/settings.js";
import { SubtitleTracker } from "./lib/subtitles.js";

const STATE_PUSH_INTERVAL_MS = 400;

let captureContext = null; // default sample rate: capture + original-audio pass-through
let speechContext = null; //  speech sample rate (24 kHz): translated speech playback
let stream = null;
let gainNode = null;
let workletNode = null;
let connection = null;
let player = null;
let subtitles = new SubtitleTracker();
let settings = null;
let state = { ...IDLE_STATE };
let pushTimer = null;
let dirty = false;

function send(message) {
  chrome.runtime.sendMessage(message).catch(() => {
    /* the service worker may be asleep; the next message wakes it */
  });
}

function update(patch, { immediate = false } = {}) {
  state = { ...state, ...patch };
  dirty = true;
  if (immediate) pushState();
}

function pushState() {
  if (player) {
    const queued = Math.round(player.queuedSeconds * 10) / 10;
    if (queued !== state.queuedSeconds) {
      state = { ...state, queuedSeconds: queued };
      dirty = true;
    }
  }
  if (!dirty) return;
  dirty = false;
  send({ type: MSG.OFFSCREEN_STATE, state });
}

function publishSubtitle({ view, changed, historyEntry }) {
  if (changed || historyEntry) send({ type: MSG.OFFSCREEN_SUBTITLE, view, historyEntry });
}

/** Original call audio level: full, ducked under translated speech, or muted. */
function applyOriginalGain() {
  if (!gainNode || !captureContext || !settings) return;
  const translationAudible = Boolean(player?.playing) && !settings.translationMuted && settings.translationVolume > 0;
  gainNode.gain.setTargetAtTime(originalGain(settings.audioMode, translationAudible), captureContext.currentTime, DUCK_RAMP_S);
}

/** The player lives in its own AudioContext at the speech sample rate (see lib/player.js). */
function ensurePlayer(sampleRate) {
  if (player && speechContext?.sampleRate === sampleRate) return player;
  player?.flush();
  speechContext?.close().catch(() => {});
  speechContext = new AudioContext({ sampleRate });
  player = new SpeechPlayer({
    context: speechContext,
    onPlayingChange: (playing) => {
      update({ speaking: playing }, { immediate: true });
      applyOriginalGain();
    },
  });
  player.setVolume(settings.translationVolume);
  player.setMuted(settings.translationMuted);
  return player;
}

function connectionStateToStatus(connState, detail) {
  switch (connState) {
    case CONNECTION_STATE.READY:
      return { status: STATUS.LISTENING, detail: "" };
    case CONNECTION_STATE.CONNECTING:
    case CONNECTION_STATE.WAITING:
      return { status: STATUS.CONNECTING, detail };
    case CONNECTION_STATE.FAILED:
      return { status: STATUS.ERROR, detail };
    default:
      return { status: STATUS.DISCONNECTED, detail: "" };
  }
}

function onServerMessage(message) {
  switch (message.type) {
    case "status":
      if (message.code === "pipeline_ready" || message.code === "transport_only") {
        update({ pipeline: message.code, detail: message.code === "transport_only" ? message.message : "" });
        publishSubtitle(subtitles.setNotice(message.code === "transport_only" ? "The backend is not processing audio." : ""));
      }
      break;
    case "transcript_final":
      update({
        transcripts: state.transcripts + 1,
        lastOriginal: message.text,
        lastOriginalLang: message.detected_lang || "",
      });
      break;
    case "translation":
      update({ translations: state.translations + 1, lastTranslation: message.text });
      break;
    case "audio_start":
      ensurePlayer(message.sample_rate).begin(message.message_id, message.sample_rate);
      break;
    case "audio_end":
      player?.end(message.message_id, message.aborted === true);
      break;
    case "error":
      // Per-utterance errors do not end the session; show the latest one in the popup.
      update({ detail: `${message.code}: ${message.message}` });
      break;
    default:
      break;
  }
  publishSubtitle(subtitles.handle(message));
}

async function start({ streamId, tabId, tabTitle, settings: newSettings }) {
  await stop({ report: false });
  settings = newSettings;
  subtitles = new SubtitleTracker();
  state = { ...IDLE_STATE, capturing: true, tabId, tabTitle, status: STATUS.CONNECTING, detail: "Starting audio capture…" };
  update({}, { immediate: true });

  try {
    stream = await navigator.mediaDevices.getUserMedia({
      audio: { mandatory: { chromeMediaSource: "tab", chromeMediaSourceId: streamId } },
      video: false,
    });
  } catch (error) {
    update({ capturing: false, status: STATUS.ERROR, detail: `Could not capture the tab's audio: ${error.message}` }, { immediate: true });
    return;
  }

  // If the tab is closed or stops producing a capturable stream, the track ends.
  stream.getAudioTracks().forEach((track) => {
    track.onended = () => stop({ detail: "The captured tab was closed or stopped sharing audio." });
  });

  try {
    captureContext = new AudioContext();
    await captureContext.audioWorklet.addModule(chrome.runtime.getURL("pcm-worklet.js"));
    const source = captureContext.createMediaStreamSource(stream);

    // Capturing a tab silences it for the user, so play it back ourselves at the chosen level.
    gainNode = captureContext.createGain();
    gainNode.gain.value = originalGain(settings.audioMode, false);
    source.connect(gainNode).connect(captureContext.destination);

    workletNode = new AudioWorkletNode(captureContext, "pcm-capture", {
      numberOfInputs: 1,
      numberOfOutputs: 0,
      channelCountMode: "max", // let the worklet see every channel and downmix itself
    });
    source.connect(workletNode);
  } catch (error) {
    await stop({ report: false });
    update({ capturing: false, status: STATUS.ERROR, detail: `Audio setup failed: ${error.message}` }, { immediate: true });
    return;
  }

  connection = new BackendConnection({
    url: settings.backendUrl,
    token: settings.token,
    targetLang: settings.targetLang,
    handlers: {
      onState: (connState, detail) => {
        if (!connection) return; // we are tearing down; stop() reports the final state itself
        const patch = connectionStateToStatus(connState, detail);
        if (connState !== CONNECTION_STATE.READY) patch.sessionId = null;
        patch.reconnectAttempt = connection?.attempt ?? 0;
        update(patch, { immediate: true });
        publishSubtitle(subtitles.setNotice(
          connState === CONNECTION_STATE.WAITING || (connState === CONNECTION_STATE.CONNECTING && patch.reconnectAttempt > 0)
            ? "Reconnecting to the backend…"
            : "",
        ));
        // A fatal error (bad token, …) ends capture so the tab is not left muted or recorded.
        if (connState === CONNECTION_STATE.FAILED) stop({ status: STATUS.ERROR, detail });
      },
      onReady: (ready) => update({ sessionId: ready.session_id, providers: ready.providers, pipeline: null }, { immediate: true }),
      onMessage: onServerMessage,
      onAudio: ({ messageId, pcm }) => {
        update({ audioBytesReceived: state.audioBytesReceived + pcm.byteLength });
        player?.enqueue(messageId, pcm);
      },
      onPing: (ms) => update({ pingMs: Math.round(ms) }),
    },
  });

  workletNode.port.onmessage = ({ data }) => {
    connection?.sendAudio(data.pcm);
    update({
      framesSent: connection?.framesSent ?? 0,
      framesDropped: connection?.framesDropped ?? 0,
      inputLevel: data.level,
    });
  };

  connection.start();
  pushTimer = setInterval(pushState, STATE_PUSH_INTERVAL_MS);
}

async function stop({ report = true, status = STATUS.DISCONNECTED, detail = "" } = {}) {
  if (pushTimer) clearInterval(pushTimer);
  pushTimer = null;
  const hadConnection = connection;
  connection = null;
  hadConnection?.stop();

  // Cut translated speech immediately: nothing queued may keep talking after Stop.
  const hadPlayer = player;
  player = null;
  if (hadPlayer) {
    hadPlayer.onPlayingChange = null;
    hadPlayer.flush();
  }
  if (speechContext) await speechContext.close().catch(() => {});
  speechContext = null;

  if (workletNode) {
    workletNode.port.onmessage = null;
    workletNode.disconnect();
  }
  workletNode = null;
  gainNode = null;
  stream?.getTracks().forEach((track) => {
    track.onended = null;
    track.stop(); // releases the capture; the tab plays through its own output again
  });
  stream = null;
  if (captureContext) await captureContext.close().catch(() => {});
  captureContext = null;
  if (report) {
    state = { ...IDLE_STATE, status, detail };
    dirty = true;
    pushState();
  }
}

function applySettings(newSettings) {
  if (!settings) return;
  const previous = settings;
  settings = newSettings;
  player?.setVolume(newSettings.translationVolume);
  player?.setMuted(newSettings.translationMuted);
  applyOriginalGain();
  if (newSettings.targetLang !== previous.targetLang) connection?.setTargetLang(newSettings.targetLang);
}

chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
  switch (message?.type) {
    case MSG.OFFSCREEN_START:
      start(message).then(() => sendResponse({ ok: true }));
      return true; // async response
    case MSG.OFFSCREEN_STOP:
      stop().then(() => sendResponse({ ok: true }));
      return true;
    case MSG.OFFSCREEN_UPDATE:
      applySettings(message.settings);
      sendResponse({ ok: true });
      return false;
    default:
      return false;
  }
});

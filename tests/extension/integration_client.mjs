// Drives the extension's real capture + connection code against a running backend, from Node.
// Used by tests/test_extension.py; not part of the extension. Usage:
//   node tests/extension/integration_client.mjs <ws-url> <token>
// Prints one JSON line describing what happened and exits 0, or exits 1 on timeout.

import { BackendConnection } from "../../extension/lib/connection.js";
import { PcmEncoder } from "../../extension/lib/pcm.js";

const [url, token] = process.argv.slice(2);
const summary = { states: [], ready: null, messages: [], audioBytes: 0, audioChunks: 0, pings: 0, framesSent: 0, framesDropped: 0 };

const timeout = setTimeout(() => {
  console.log(JSON.stringify({ ...summary, timedOut: true }));
  process.exit(1);
}, 10000);

function finish() {
  clearTimeout(timeout);
  summary.framesSent = connection.framesSent;
  summary.framesDropped = connection.framesDropped;
  connection.stop();
  console.log(JSON.stringify(summary));
  setTimeout(() => process.exit(0), 100);
}

// 48 kHz stereo sine in 128-sample blocks: exactly what the AudioWorklet receives from Chrome.
function sendAudio(seconds) {
  const encoder = new PcmEncoder(48000);
  const total = Math.round(48000 * seconds);
  for (let start = 0; start + 128 <= total; start += 128) {
    const block = new Float32Array(128);
    for (let i = 0; i < 128; i++) block[i] = 0.4 * Math.sin((2 * Math.PI * 440 * (start + i)) / 48000);
    for (const frame of encoder.push([block, block])) connection.sendAudio(frame.pcm);
  }
}

const connection = new BackendConnection({
  url,
  token,
  targetLang: "en-IN",
  handlers: {
    onState: (state, detail) => {
      summary.states.push(state);
      if (state === "failed") {
        summary.failure = detail;
        finish();
      }
    },
    onReady: (ready) => {
      summary.ready = ready;
      sendAudio(1.2);
    },
    onMessage: (message) => {
      summary.messages.push(message);
      if (message.type === "audio_end") connection.setTargetLang("kn-IN");
      if (message.type === "status" && message.code === "config_updated") finish();
    },
    onAudio: ({ pcm }) => {
      summary.audioBytes += pcm.byteLength;
      summary.audioChunks += 1;
    },
  },
});
connection.start();

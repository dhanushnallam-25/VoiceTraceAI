# VoiceTrace AI

Real-time multilingual speech-to-text, translation, and voice synthesis for **Google Meet** and browser tabs. VoiceTrace AI combines a **Manifest V3 Chrome Extension** (`extension/`) with a local **Python FastAPI WebSocket backend** (`backend/`) powered by **Gnani AI** (`prisma-v3.0` STT and `timbre-v2.5` TTS).

---

## Features

- **Live Browser Tab Audio Capture:** Captures audio directly from Google Meet or any active browser tab via `chrome.tabCapture` and an MV3 Offscreen Document (`AudioWorklet` resampling to 16 kHz mono Int16 PCM).
- **Real-Time Indian Language Recognition:** Streams 32 ms (512-sample) PCM frames to **Gnani AI Prisma (`prisma-v3.0`)** with automatic Indian language detection (`indic-auto`) and long-monologue commit protection.
- **Subtitles-Only or Full Translation Mode:**
  - Automatically skips translation and TTS when the spoken language matches your target language (zero extra latency or credits).
  - Supports pure speech-to-text / subtitles-only mode via `TRANSLATION_PROVIDER=mock` using only `GNANI_API_KEY`, or pluggable LLM translation.
- **24 kHz Voice Synthesis:** Synthesizes translated speech via **Gnani AI Timbre (`timbre-v2.5`)** in strict spoken utterance order.
- **Local-First Security:** WebSocket endpoint bound to `127.0.0.1` with token authentication (`VOICETRACE_CLIENT_TOKEN`) and explicit user consent disclosure in the extension popup.

---

## Architecture

```text
Google Meet / Browser Tab
        │  (chrome.tabCapture → 16 kHz mono Int16 PCM, 512 samples/frame)
        ▼
Chrome Extension (Offscreen AudioWorklet + Popup UI)
        │  (WebSocket ws://127.0.0.1:8765/ws)
        ▼
FastAPI Backend (backend/pipeline.py)
   ├──► Gnani AI Prisma STT (prisma-v3.0)  ──► Original Subtitles
   ├──► Translation Provider (mock / LLM)  ──► Translated Subtitles
   └──► Gnani AI Timbre TTS (timbre-v2.5)  ──► 24 kHz Mono PCM Audio
```

---

## Project Structure

```text
VoiceTraceAI/
├── backend/              # FastAPI server, WebSocket protocol, Gnani STT/TTS & pipeline
├── extension/            # Chrome Manifest V3 extension (popup, background, offscreen, lib)
├── scripts/              # CLI smoke tests & local client token generator
├── tests/                # Pytest suite (backend/pipeline) & Node.js unit tests (extension)
├── .env.example          # Environment variable template
├── pytest.ini            # Pytest configuration
└── requirements.txt      # Python dependencies
```

---

## Quick Start

### 1. Backend Setup

```bash
# Create and activate virtual environment
python -m venv .venv
.venv\Scripts\activate        # Windows
# source .venv/bin/activate     # macOS/Linux

# Install dependencies
pip install -r requirements.txt

# Configure environment variables
cp .env.example .env
```

Edit `.env` and add your **Gnani AI API key**. For subtitles-only / same-language live captioning without external translation keys, set `TRANSLATION_PROVIDER=mock`:

```env
GNANI_API_KEY=your_gnani_api_key_here
TRANSLATION_PROVIDER=mock
```

Generate a local client token and start the FastAPI server:

```bash
python -m scripts.generate_client_token --show
uvicorn backend.main:app --host 127.0.0.1 --port 8765
```

---

### 2. Load the Chrome Extension

1. Open `chrome://extensions` in Google Chrome.
2. Enable **Developer mode** (top-right toggle).
3. Click **Load unpacked** and select the `extension/` folder inside this repository (`VoiceTraceAI/extension`).
4. Open a Google Meet call (or any browser tab with speech), click the **VoiceTrace AI** icon in your toolbar:
   - Accept the privacy disclosure.
   - Paste your **Client Token** under Connection.
   - Keep **Original Tab Audio** on **Pass-through** so Google Meet participants remain audible.
   - Choose your **Target Language** (set it to match the spoken language, e.g. `en-IN`, for pure same-language live captions).
   - Click **Start translation**.

> **Note:** Keep the captured Google Meet tab active/visible while recording so Chrome does not throttle the background tab's audio stream. `chrome.tabCapture` captures remote participants' audio from the tab.

---

## Optional: Floating Live Caption Overlay on Google Meet

By default, live subtitles appear inside the extension popup (`extension/popup.html`). To render a floating subtitle bar directly on top of the Google Meet window so captions stay visible when you click away from the popup, add the following files and snippets to `extension/`:

### 1. Update `extension/manifest.json`
Add `"content_scripts"` to your manifest:

```json
"content_scripts": [
  {
    "matches": ["https://meet.google.com/*"],
    "js": ["content.js"],
    "css": ["content.css"]
  }
]
```

### 2. Create `extension/content.css`

```css
#voicetrace-caption-box {
  position: fixed;
  bottom: 84px;
  left: 50%;
  transform: translateX(-50%);
  z-index: 999999;
  max-width: 720px;
  width: 80%;
  background: rgba(15, 23, 42, 0.88);
  color: #f8fafc;
  padding: 12px 18px;
  border-radius: 12px;
  font-family: system-ui, -apple-system, sans-serif;
  text-align: center;
  box-shadow: 0 8px 24px rgba(0, 0, 0, 0.35);
  pointer-events: none;
  transition: opacity 0.25s ease;
}
#voicetrace-caption-box.hidden {
  opacity: 0;
}
#voicetrace-caption-orig {
  font-size: 13px;
  color: #94a3b8;
  margin-bottom: 4px;
}
#voicetrace-caption-trans {
  font-size: 18px;
  font-weight: 600;
  line-height: 1.4;
}
```

### 3. Create `extension/content.js`

```javascript
const box = document.createElement("div");
box.id = "voicetrace-caption-box";
box.className = "hidden";
box.innerHTML = `
  <div id="voicetrace-caption-orig"></div>
  <div id="voicetrace-caption-trans"></div>
`;
document.body.appendChild(box);

const origEl = document.getElementById("voicetrace-caption-orig");
const transEl = document.getElementById("voicetrace-caption-trans");
let hideTimer = null;

function showCaption(orig, trans) {
  if (orig !== null) origEl.textContent = orig;
  if (trans !== null) transEl.textContent = trans;
  box.classList.remove("hidden");
  clearTimeout(hideTimer);
  hideTimer = setTimeout(() => box.classList.add("hidden"), 8000);
}

chrome.runtime.onMessage.addListener((msg) => {
  if (msg?.type === "transcript_final") {
    showCaption(`[${msg.language_code || ""}] ${msg.text}`, "");
  } else if (msg?.type === "translation") {
    showCaption(null, msg.translated_text || msg.text);
  }
});
```

### 4. Forward Subtitles in `extension/background.js`
Wherever `background.js` receives `transcript_final` or `translation` messages from `offscreen.js`, forward them to the captured tab:

```javascript
if (activeTabId) {
  chrome.tabs.sendMessage(activeTabId, message).catch(() => {});
}
```

After saving these changes, click **Reload (↻)** on the **VoiceTrace AI** card in `chrome://extensions` and refresh your Google Meet tab.

---

## Running Tests

**Python offline test suite (153 tests):**
```bash
pytest -q
```

**Chrome extension JavaScript unit tests (31 tests):**
```bash
node --test "tests/extension/*.test.js"
```

**Live end-to-end smoke test (requires `GNANI_API_KEY` and running backend):**
```bash
python -m scripts.pipeline_smoke
```

---

## Supported Languages

English (`en-IN`), Hindi (`hi-IN`), Kannada (`kn-IN`), Telugu (`te-IN`), Tamil (`ta-IN`), Malayalam (`ml-IN`), Marathi (`mr-IN`), Gujarati (`gu-IN`), Bengali (`bn-IN`), and Punjabi (`pa-IN`).
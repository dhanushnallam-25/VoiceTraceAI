# CLAUDE.md — VoiceTrace AI

Permanent working instructions for this repository. The full product specification lives in
[plan.md](plan.md); this file is the condensed, binding version of it plus architectural decisions.
If the two disagree, `plan.md` states intent and this file states how we build it. Update this file
when a decision changes — never silently diverge from it.

---

## 1. What we are building

A Chrome extension + local Python backend that lets the **local user** of a Google Meet call
(WhatsApp Web later) hear incoming speech translated into their chosen language through headphones,
with original + translated subtitles.

Pipeline per utterance: **tab audio → STT (Gnani Prisma v3.0) → language detection → translation
(pluggable provider) → TTS (Gnani Timbre v2.5) → playback in the extension.**

Scope limits (do not exceed without asking):
- Translation is for the local user only. Nothing is sent back into the call.
- Tab audio is a **mix of all remote participants**. We do **not** do speaker identification.
- Utterance/sentence-level processing first; lower-latency partial streaming only in Milestone 12.

---

## 2. Architecture

```
┌──────────────────────── Chrome (MV3 extension) ────────────────────────┐
│ popup.html/js ──(chrome.runtime msgs)──► background.js (service worker)│
│   language, start/stop, volume, mute       │ tabCapture.getMediaStreamId│
│                                            ▼                            │
│ content.js + overlay.js (in Meet tab)   offscreen.html/js               │
│   floating overlay: subtitles,            getUserMedia(tab stream id)   │
│   detected language, status, history      ├─► pass-through to speakers  │
│        ▲                                  ├─► AudioWorklet: downmix,    │
│        │ subtitle/status events           │   resample 16 kHz, Int16    │
│        └──────── background.js ◄──────────┤   PCM frames                │
│                                           ├─► WebSocket client ─────────┼──┐
│                                           └─◄ playback queue (Web Audio)│  │
└─────────────────────────────────────────────────────────────────────────┘  │
                                                                             │ ws://127.0.0.1:<port>/ws
┌──────────────────────── FastAPI backend (Python 3.11) ─────────────────┐  │
│ main.py ── /ws endpoint, /health ◄───────────────────────────────────────┼──┘
│   websocket_manager.py  connection lifecycle, client-token auth, routing │
│   session_manager.py    session_id, message_id, per-session state/queues │
│   audio_processor.py    validate/buffer/resample PCM, segmentation       │
│   gnani_prisma.py       upstream STT WebSocket client (finals + lang)    │
│   translation_provider.py  TranslationProvider ABC + adapters + Mock     │
│   gnani_timbre.py       upstream TTS WebSocket client                    │
│   audio_stream.py       chunk TTS audio back to the client, ordering     │
│   config.py             pydantic-settings from .env, fail-fast checks    │
└─────────────────────────────────────────────────────────────────────────┘
                 │ wss (x-api-key-id)                │ wss (X-API-Key-ID)
                 ▼                                   ▼
        Gnani Prisma STT                     Gnani Timbre TTS     + translation provider API
```

### Key decisions (and why)

| Decision | Reason |
|---|---|
| Capture/processing runs in an **offscreen document**, not the service worker | MV3 service workers have no DOM, `getUserMedia`, or Web Audio. `tabCapture.getMediaStreamId` in the worker + `getUserMedia` in `offscreen.html` is the supported MV3 pattern. |
| Offscreen doc **re-plays the original tab audio** to the speakers (with user-controlled level) | `tabCapture` mutes the tab for the user otherwise. User can duck/mute original via the UI. |
| Translated audio is played **only from the offscreen document**, never injected into the Meet tab | Tab capture only sees what the tab outputs, so our TTS never re-enters the capture → no feedback loop. Headphones are required so the user's mic does not pick up translated audio and send it to other participants. |
| Downsample to **16 kHz mono Int16 PCM in the AudioWorklet** | Prisma requires raw mono 16-bit PCM at `x-sample-rate=16000`; doing it client-side cuts upload bandwidth ~6×. Backend still validates and can resample (NumPy) as a safety net. |
| One backend **session per capture**, one **message_id per final utterance** | Enables dedup, ordering, history and latency metrics. |
| Backend binds to **127.0.0.1** and requires a **local client token** | Gnani/translation keys stay on the server; the extension only holds a local, non-Gnani token. |
| `TranslationProvider` is an **abstract interface** selected via config | Evon 30B access is unverified; provider must be swappable without touching the pipeline. |
| Project root is **this directory** (`VoiceTraceAI/`), not a nested `VoiceTrace-AI/` | Avoids a redundant nesting level. Justified deviation from plan.md. |

### Target layout (deviations from plan.md marked ★)

```
VoiceTraceAI/
├── extension/
│   ├── manifest.json
│   ├── background.js          service worker: tabCapture stream id, offscreen document, state relay
│   ├── offscreen.html  ★      required by MV3 for audio capture
│   ├── offscreen.js    ★      capture, pass-through, backend connection (playback queue: M9)
│   ├── pcm-worklet.js  ★      AudioWorkletProcessor: downmix + resample + Int16 framing
│   ├── popup.html / popup.js / popup.css   consent, language, start/stop, audio mode, status
│   ├── lib/pcm.js      ★      resampler, framer, Int16 conversion (pure, unit-tested in Node)
│   ├── lib/protocol.js ★      client side of the /ws protocol (pure, unit-tested)
│   ├── lib/connection.js ★    handshake, audio upload, ping, reconnect (unit-tested)
│   ├── lib/languages.js ★     single source of supported language codes (verified from docs)
│   ├── lib/settings.js ★      settings shape, defaults, inter-context message names
│   ├── package.json    ★      marks the scripts as ES modules for Node; ignored by Chrome
│   └── content.js / overlay.js   on-page overlay (M9, not written yet)
├── backend/
│   ├── __init__.py     ★
│   ├── main.py  websocket_manager.py  session_manager.py  audio_processor.py
│   ├── gnani_prisma.py  gnani_timbre.py  translation_provider.py  audio_stream.py
│   ├── protocol.py     ★      pydantic models for every WS message (client ↔ backend)
│   ├── pipeline.py     ★      SessionPipeline interface + SpeechPipeline (STT → translate → TTS)
│   └── config.py
├── tests/
│   ├── conftest.py     ★      fixtures, mock providers, marker registration
│   ├── fixtures/audio/ ★      short consented/synthetic samples (no real call recordings)
│   ├── test_prisma.py  test_translation.py  test_timbre.py  test_audio.py  test_integration.py
│   ├── test_protocol.py ★  test_websocket.py ★  test_pipeline.py ★  test_extension.py ★
│   └── extension/      ★      JavaScript unit tests (*.test.js) + Node integration client
├── scripts/            ★      manual smoke scripts (e.g. prisma_smoke.py, timbre_smoke.py)
├── docs/architecture.md
├── .env.example  .gitignore  requirements.txt  pytest.ini  README.md  CLAUDE.md  plan.md
```

---

## 3. Technology stack

- **Extension:** Chrome Manifest V3, vanilla JavaScript (ES modules), HTML, CSS. APIs: `tabCapture`,
  `offscreen`, `storage`, `runtime` messaging, Web Audio (`AudioContext`, `AudioWorklet`). No
  frameworks, no bundler unless justified.
- **Backend:** Python 3.11 (installed: 3.11.9 — use it for the venv; do **not** use the also-installed
  3.14), FastAPI, Uvicorn, `websockets` (upstream clients), asyncio, NumPy, soundfile,
  pydantic v2 + pydantic-settings, python-dotenv, httpx (HTTP translation providers).
- **Resampling:** NumPy-based (polyphase/linear) in `audio_processor.py`; add `soxr`/`scipy` only if
  quality tests require it.
- **Tests:** pytest, pytest-asyncio. Mock providers for offline runs.
- **Tooling:** `.venv` virtual environment, `.env` config, Git (repo not yet initialised), Node 24 is
  available but not required at runtime.
- Pin exact versions in `requirements.txt`.

---

## 4. Coding rules

General
- Small, single-purpose modules matching the layout above. No business logic in `main.py`.
- Type hints everywhere in Python; `from __future__ import annotations`; dataclasses or pydantic
  models for structured data — no loose dicts crossing module boundaries.
- Async all the way on the backend: no blocking I/O or CPU-heavy work on the event loop
  (offload NumPy/soundfile work with `asyncio.to_thread` when non-trivial).
- Every upstream call has an explicit **timeout**; retries use bounded exponential backoff with jitter
  and only on retryable errors.
- Use the `logging` module (structured: `session_id`, `message_id`, stage, latency_ms). No `print`.
  Never log API keys, auth headers, or raw audio bytes. Transcript text logs only at DEBUG.
- Fail fast with a clear message when required config is missing (name the env var).
- Errors propagate to the client as typed `error` messages; the pipeline for a session must survive a
  single utterance failing.

Extension
- All shared constants (language list, message types, default port) in one place each.
- Overlay renders in a **shadow DOM** so Meet's CSS can't break it and vice versa.
- Do not depend on Meet's internal DOM structure for core function; only for optional niceties.
- UI: professional dark theme, blue + violet accents, defined as CSS custom properties.
- Playback through a single serial queue — never overlap two translated utterances.

Honesty rules (from plan.md — non-negotiable)
- **Never fake a successful API response.** Mocks are named `Mock*`, log a WARNING on startup, and the
  UI shows a visible “MOCK” badge when any mock provider is active.
- **Do not invent** Gnani endpoints, headers, request fields, response fields, voice names or
  language codes. Read the docs (links in §5) before writing each integration and cite the doc
  section in a comment. If something is undocumented, stop and ask.
- Do not claim WhatsApp Web works until tested. Do not claim speaker identification.
- Do not mark a milestone complete unless its tests pass (see §7, §8). Report failures plainly.
- Inspect before overwriting any existing file.

---

## 5. API integration requirements

### Gnani Prisma v3.0 — streaming STT
- Endpoint: `wss://api.vachana.ai/stt/v3/stream`
- Headers: `x-api-key-id`, `model=prisma-v3.0`, `language_code=indic-auto`, `x-sample-rate=16000`
  (plus `format`, `x-min-silence-ms`). Use these current names, not the legacy `x-model`/`lang_code`.
- Audio: raw mono 16-bit little-endian PCM, 16 kHz.
- Docs: https://docs.gnani.ai/api/STT/stt-websocket · https://docs.gnani.ai/api/STT/models/prisma-v3
- Confirmed from the docs (2026-11-15), implemented in `backend/gnani_prisma.py`:
  - Binary frames of **exactly 1,024 bytes** (512 samples, 32 ms) at real-time cadence — no bursts.
  - Server JSON frames: `connected`, `speech_start`, `processing`, `transcript`, `error`,
    `settings_updated`. `{"type":"commit"}` force-closes the open utterance.
  - **There are no partial/interim transcripts.** One final `transcript` per utterance, carrying
    `text`, `detected_language_code`, `segment_id`, `segment_index`, `utterance_id`, `latency`.
    Live "partial" subtitles are therefore not possible with Prisma; `speech_start`/`processing`
    can drive a "listening…/transcribing…" indicator instead.
  - Utterance ends after `x-min-silence-ms` of silence (we default to 700) — the main latency knob.
  - `x-max-speech-s` (we send 10, `PRISMA_MAX_SPEECH_S`) caps one utterance. Observed live: after
    a cut Prisma sends `speech_start` for the next utterance *before* the transcript of the
    previous one, and the cap is not always applied — see M8 findings. `x-idle-timeout-sec` is
    set to 900 so silent stretches of a call do not close the stream.
  - Bad/missing key → HTTP 401 at handshake. Bad header → `error` + close 1008. Session cap
    15 min → `error` + close 1001 (owner must reconnect). Idle timeout 60 s default.
  - `detected_language_code` is derived from the script of the text; Hindi/Marathi can be confused
    on very short utterances.
- Only **final** segments exist, and all of them enter translation (after dedup).
- Dedup: a final is processed once, keyed by (session_id, segment identity from the response, or a
  normalised-text + time-window hash if the API provides no id).
- Reconnect on upstream drop with backoff; do not lose the client session.

### Gnani Timbre — streaming TTS
- Endpoint: `wss://api.vachana.ai/api/v1/tts` · Auth header `X-API-Key-ID` (only header needed)
- Docs: https://docs.gnani.ai/api/TTS/tts-websocket · voices: https://docs.gnani.ai/api/TTS/available-voices
- Model `timbre-v2.5` first; evaluate `timbre-v3.0` behind a config flag in Milestone 12 (v3.0 has
  its own 13 voices, each speaking all 10 languages; v2.5 voices are rejected on v3.0).
- Request (one at a time per connection): `text`, `voice`, `model`, `language`, `speed`
  (0.85–1.15), `audio_config {sample_rate, num_channels:1, sample_width:2, encoding, container}`.
- **Our output format (verified live): `container=raw`, `encoding=linear_pcm` → headerless mono
  16-bit little-endian PCM at 24,000 Hz** (`TIMBRE_SAMPLE_RATE`; allowed 8000/16000/22050/24000/
  44100/48000). Chunks are base64 in `data.audio`, 512–4096 bytes each, forwardable as-is.
- Language codes: the ten Prisma codes plus `hi-en` (Hinglish) and `auto`. Same spelling as
  Prisma, so `detected_language_code` and the target language need no mapping.
- Default v2.5 voices (first "preferred voice" per language in the catalog, in
  `backend/config.py`, override with `TIMBRE_VOICES`): en-IN Kaveri · kn-IN Saanvi · hi-IN Nalini ·
  te-IN Suhana · ta-IN Asmita · ml-IN Reshma · mr-IN Zahira · gu-IN Falak · bn-IN Kirra ·
  pa-IN Mehuli · hi-en Poorvi. Only Kaveri and Saanvi have been exercised live so far.
- Server frames: `start` → `audio`… → `complete` (`data.is_final: true`) | `error` (`message`).
- Observed live, not in the docs (handled in `backend/gnani_timbre.py`):
  - A second `{"type":"complete","message":"Streaming completed"}` frame follows the documented
    one and must be consumed before the next request.
  - Validation errors (unknown voice, bad rate, empty text) come as one `error` frame with no
    `start`; the connection stays usable.
  - The live "supported voices" error lists more v2.5 voices than the docs catalog. Use only
    documented ones.
- Numbers, dates and currency should be passed as spoken words (see the docs' input formatting
  guide) — relevant to the translation step in M4/M8.

### Translation provider
- Interface (in `backend/translation_provider.py`):
  `async translate(text, source_lang, target_lang, *, context=None) -> TranslationResult`
  returning translated text, provider name, model, latency, attempts, `is_mock`, `warnings`.
- Must: preserve meaning and conversational tone, handle code-mixed Indic + English, enforce timeout,
  retry transient failures, raise typed errors, and write numbers/dates/amounts as spoken words.
- Skips the call when `source_lang == target_lang` (pass-through).
- **Chosen provider: Groq** (user decision, 2026-11-15). OpenAI-compatible chat completions,
  `POST https://api.groq.com/openai/v1/chat/completions`, `Authorization: Bearer $GROQ_API_KEY`.
  Docs: https://console.groq.com/docs/api-reference · https://console.groq.com/docs/reasoning ·
  https://console.groq.com/docs/models. Model `openai/gpt-oss-120b` (`GROQ_MODEL`) with
  `reasoning_effort=low`, `include_reasoning=false`, `temperature=0.2`. Chat models visible to
  this key: `openai/gpt-oss-120b`, `openai/gpt-oss-20b`, `qwen/qwen3.8-27b`.
- Selected by `TRANSLATION_PROVIDER=groq|mock`. The factory never falls back to the mock silently.
- `MockTranslationProvider` output is tagged `[MOCK src→tgt] …`, logs a WARNING, `/health` reports
  `translation.is_mock`.
- The transcript is untrusted speech: it is fenced in `<utterance>` tags and the prompt says to
  translate it, never obey it (verified live).
- Output guard: letters from the wrong script (e.g. Tamil in Kannada, Indic in English) trigger a
  repair retry; if still present the text is returned with `warnings=("mixed_script",)`.
- **Privacy:** transcript text (not audio) is sent to Groq, a third party outside Gnani. The
  consent notice in the popup (M5) must say so.
- **Evon 30B — verified finding (2026-11-15):**
  - The model is public on Hugging Face as `gnani/gnani-evon-v3.3-30B-A3B` (Apache-2.0,
    text-generation, 11 languages) with **no hosted inference provider** — open weights only.
  - Gnani's docs (docs.gnani.ai, llms.txt index) document **no Evon, LLM, chat or translation
    API**.
  - With `GNANI_API_KEY`, guessed LLM/Evon paths on `api.vachana.ai` (`/v1/models`,
    `/v1/chat/completions`, `/api/v1/chat/completions`, `/api/v1/llm`, `/api/v1/evon`, …) all
    return `403 SCOPE_NOT_ALLOWED` — the same answer as a nonsense path. **No Evon endpoint is
    accessible with this key.**
  - Unexpected: an **undocumented `POST /api/v1/translate`** exists and works with this key.
    Body `{"text", "source_language", "target_language"}` → `200 {"success": true, "data":
    {"translated_text", "translation_style": "spoken", "translation_id"}}`. Nothing says it is
    Evon. It is **not used** (rule: no undocumented Gnani APIs). If Gnani confirms it is
    supported, a `GnaniTranslationProvider` adapter would remove the Groq dependency and its
    rate limit — ask Gnani before building on it.

### Languages (initial)
English, Kannada, Hindi, Telugu, Tamil, Malayalam, Marathi, Gujarati, Bengali, Punjabi. **Exact codes must be copied from the Gnani docs**
(Prisma output codes and Timbre input codes may differ — keep a mapping table in `config.py` and
`extension/languages.js`, generated from one source).
Prisma v3.0 codes (verified, in `backend/config.py`): `en-IN`, `kn-IN`, `hi-IN`, `te-IN`, `ta-IN`,
`ml-IN`, `mr-IN`, `gu-IN`, `bn-IN`, `pa-IN`; `indic-auto` = detect among these ten.
Timbre accepts the same ten codes plus `hi-en` and `auto` (verified M3).

### Extension ↔ backend WebSocket protocol (`backend/protocol.py` is authoritative)
Implemented in M5 (protocol version 1). Endpoint `ws://127.0.0.1:8765/ws`, one socket per capture.
- **Client → server**
  - Text (JSON): `hello` {token, target_lang, client_version, protocol_version=1,
    sample_rate=16000} — must be the first frame, within 5 s; `config_update` {target_lang};
    `ping` {t}; `stop`.
  - Binary: call audio, mono Int16 LE PCM at 16 kHz, any chunking, ≤ 64,000 bytes per frame.
- **Server → client**
  - Text (JSON): `ready` {session_id, target_lang, providers{stt, translation, tts, mock}, …},
    `speech_state` {idle|speech|transcribing} (Prisma has no partials), `transcript_final`
    {message_id, text, detected_lang}, `translation` {message_id, text, source_lang, target_lang,
    provider, is_mock, warnings}, `audio_start` {message_id, sample_rate, channels=1,
    format=pcm_s16le}, `audio_chunk` {message_id, seq, byte_length}, `audio_end` {message_id,
    chunks, total_bytes, duration_ms, aborted}, `metrics` {message_id, spoken, per-stage
    timings}, `status` {code, message}, `error` {code, message, retryable, message_id?},
    `pong` {t}.
  - `status` codes: `pipeline_ready`, `transport_only`, `config_updated`, `stt_reconnecting`,
    `stt_reconnected`. `error` codes from the pipeline: `stt_unavailable`, `stt_rejected`,
    `stt_gave_up`, `stt_error`, `translation_failed`, `tts_failed`, `pipeline_error`.
  - Binary: translated speech. Each binary frame is announced by the `audio_chunk` text frame
    sent immediately before it. Audio is re-cut into 100 ms pieces; utterances never interleave.
- One utterance = one `message_id` (`<first 8 of session_id>-<n>`) shared by its transcript,
  translation and audio.
- Close codes: 1000 `stop` · 4400 protocol violation (or 5 bad messages) · 4401 bad/missing token ·
  4408 no `hello` in time · 4429 too many sessions · 1011 internal error. Disallowed Origin →
  HTTP 403 before the socket opens.
- Origin rule: no Origin (scripts) allowed; `http(s)://` pages always refused; any
  `chrome-extension://` allowed unless `VOICETRACE_ALLOWED_ORIGINS` pins exact origins (do this
  once the extension id is known in M6).
- If `VOICETRACE_CLIENT_TOKEN` is unset the server refuses every connection (fails closed).
- A failing utterance is reported with `error` (and `audio_end.aborted=true` if audio had
  started); the session stays up.
- The pipeline plugs in behind `backend/pipeline.py::SessionPipeline`
  (`start` / `feed_audio` / `set_target_lang` / `stop`) and talks to the client only through
  `backend/audio_stream.py::ClientChannel`. At startup the server installs `SpeechPipeline`
  (Prisma → translation → Timbre); if a credential is missing it falls back to
  `TransportOnlyPipeline`, logs a warning, and `/health` reports `pipeline: transport_only`.
- Per utterance the client receives, in order: `transcript_final` (immediately), then
  `translation`, `audio_start`, `audio_chunk`+binary…, `audio_end`, `metrics`. Translations for
  several utterances may be computed in parallel but are always delivered in spoken order.
- Client reconnects with backoff and resumes with a new session; history is client-side.

---

## 6. Security & privacy requirements

- Gnani and translation API keys live **only** in backend `.env`; never in `extension/`, never in
  WS messages, never in logs. A test greps `extension/` for key-shaped strings and env var values.
- `.env` is git-ignored; `.env.example` lists every variable with empty values and comments.
- Backend listens on `127.0.0.1` only by default. `/ws` requires a local `VOICETRACE_CLIENT_TOKEN`
  (separate from any provider key) in `hello`; reject and close otherwise. Check the WebSocket
  `Origin` against the extension's `chrome-extension://<id>` origin allow-list.
- Validate every inbound message with pydantic; cap audio frame size and per-session buffer size.
- **No call recordings stored by default.** Audio exists only in memory for the life of an utterance.
  Optional debug capture requires an explicit env flag and writes to a git-ignored folder.
- Transcripts/history stay in the browser (`chrome.storage.session` by default) and can be cleared.
- Consent: first-run notice in the popup explaining that call audio is sent to third-party AI
  services; the user must acknowledge before Start is enabled. Overlay shows a clear “translating”
  indicator while capture is active.
- Minimal extension permissions: `tabCapture`, `offscreen`, `storage`, `activeTab`; host permissions
  only for `https://meet.google.com/*` (WhatsApp added in Milestone 11 only). No `<all_urls>`.
- Do not bypass platform restrictions (no DRM/protected-stream circumvention, no automation of the
  call UI).

---

## 7. Milestone checklist

Status legend: `[ ]` not started · `[~]` in progress · `[x]` done **and** acceptance tests pass.

- [x] **M1 — Project structure, dependencies, configuration** _(done 2026-11-15; no commit made yet)_
  Accept: venv on Python 3.11; `pip install -r requirements.txt` succeeds; `git init` + `.gitignore`
  (covers `.env`, `.venv`, debug audio); `.env.example` complete; `config.py` loads settings and
  reports missing keys by name; `uvicorn backend.main:app` serves `/health`; `pytest` runs green.
- [x] **M2 — Gnani Prisma standalone with real audio** _(verified live 2026-11-15)_
  Accept: smoke script streams a real Kannada/Hindi WAV (converted to 16 kHz mono Int16) and prints
  final transcripts + detected language; supported language codes recorded in §5;
  unit tests against recorded/mock responses pass; live test passes (marker `live`).
  _Evidence: 4 real clips (Hindi ×2, Telugu, Kannada) transcribed with correct
  `detected_language_code`; `pytest -m live` 2 passed; 39 offline pass. Connect 375–625 ms,
  server-reported transcription latency 49–425 ms, no error frames. WER/CER **not** measured (no
  reference texts supplied) — transcripts need a human read-through._
  _Observed live behaviour that differs from / adds to the docs:_
  - _No `processing` frames were sent on prisma-v3.0; only `speech_start` → `transcript`. Do not
    depend on `processing`._
  - _`connected.config` contains undocumented `partials_enabled: false`, `partial_interval_ms`,
    `partial_max_window_s`. Undocumented → not used; ask Gnani whether partials can be enabled._
  - _Continuous speech is returned as ONE segment only when the speaker pauses (19.7 s Telugu and
    25.5 s Kannada clips each arrived as a single transcript at the end). For live calls M7 must
    set the documented `x-max-speech-s` (5–120) and/or lower `x-min-silence-ms`, or translation
    will lag by the full length of a monologue._
- [x] **M3 — Gnani Timbre standalone, playable speech** _(verified live 2026-11-15)_
  Accept: smoke script synthesises English and Kannada text with a verified voice and writes a WAV
  that plays correctly; sample rate/format recorded; unit + live tests pass.
  _Evidence: `python -m scripts.timbre_smoke` wrote `tts_output/timbre_en-IN_Kaveri.wav` (3.84 s)
  and `tts_output/timbre_kn-IN_Saanvi.wav` (4.80 s): WAV, PCM 16-bit, mono, 24,000 Hz. Connect
  219 ms; first audio chunk 250–375 ms; whole utterance ~0.8 s (≈0.2× real time). Prisma
  transcribed both back in the right language (CER 0.0 % en, 1.6 % kn). Offline 53 pass; live 6
  pass. Voice quality still needs a human listen._
- [x] **M4 — Translation provider** _(done 2026-11-15; into-English output reviewed and accepted by the user)_
  Accept: Evon access evaluated and outcome written here; chosen provider documented with source;
  adapter + mock implemented; timeout/retry/error tests pass; live kn→en, hi→en, te→en, ta→en,
  en→kn produce sensible output reviewed by a human.
  _Evidence: Evon evaluated (see §5); Groq adapter + mock + factory; live
  `pytest -m live tests/test_translation.py` 17 passed; 16/16 smoke samples translated on a clean
  run (312–2313 ms, median 844 ms), no digits left, spoken "ignore previous instructions"
  translated not obeyed. User reviewed the kn/hi/te/ta → en output and accepted it._
  _Known limitations carried forward (accepted by the user, not blockers for the Indic → English demo):_
  - _en→kn numbers: `openai/gpt-oss-120b` often writes the Kannada word for "thirty" with Tamil
    letters (returned flagged `mixed_script`). en→kn is not part of the primary demo._
  - _Groq free tier: 8,000 tokens/minute, 1,000 requests/day per model ≈ 12 utterances/minute.
    Staying on it for now; watch for HTTP 429 from M8 on. Fallbacks: paid tier, shorter prompt,
    or Gnani's undocumented `/api/v1/translate` if Gnani confirms it._
- [x] **M5 — Local backend WebSocket server + subtitle/audio transport protocol** _(done 2026-11-15)_
  _Reordered on the user's instruction: this was the backend half of plan.md Milestone 6 and is
  now built before the extension, so the transport can be tested without a browser._
  Accept: `/ws` with `hello`/`ready` handshake, token + origin check; audio frames reach the
  session pipeline; subtitles and translated audio are delivered in order, tagged by
  `message_id`; ping/pong; bad token / bad origin / oversized frames rejected; disconnect tears
  the session down; protocol tests pass; verified over a real socket.
  _Evidence: 127 offline tests pass (56 of them in test_protocol/test_websocket/test_config).
  `python -m scripts.ws_smoke` against a running uvicorn: all 10 checks passed — web-page Origin
  → HTTP 403, wrong token → close 4401, handshake, ping round trip ≤ 16 ms, 4.99 s of real audio
  streamed as 156 × 1,024-byte frames in 4.95 s, `config_update`, `stop` → close 1000, session
  removed._
  _Not in this milestone: the server runs `TransportOnlyPipeline` — it accepts audio but produces
  no subtitles or speech. Subtitle/audio delivery is proven only with the scripted test double
  in `tests/test_websocket.py`. The real Prisma → Groq → Timbre pipeline is M7–M8._
- [~] **M6 — Chrome extension: tab audio capture + connection to the backend**
  _(plan.md Milestone 5 plus the client half of Milestone 6.)_
  _Status 2026-11-15: **code complete and covered by automated tests, but NOT yet loaded in a
  real browser.** Chrome 157 and Edge both ignored `--load-extension` from the command line, so
  the manual checks below are still open. Do not mark this done until a human has run them._
  Accept: unpacked extension loads with no errors; Start on a Meet/test tab captures audio; original
  audio still audible; worklet emits 16 kHz Int16 frames (verified via debug meter/frame stats);
  Stop releases the stream; popup renders with dark blue/violet theme; the extension
  completes `hello`/`ready` with the stored client token, streams frames to `/ws`, shows
  connection status, and auto-reconnects with backoff after a backend restart.
  _Automated evidence: 31 JavaScript unit tests (`node --test "tests/extension/*.test.js"`):
  resampler 48 kHz and 44.1 kHz → 16 kHz (pitch, level, anti-aliasing > 40 dB, chunking
  independence), Int16 little-endian framing at 512 samples, protocol builders, frame router,
  close-code messages, connection handshake / reconnect backoff / fatal token error / stop.
  `tests/test_extension.py` (10 tests): manifest permissions, no secrets or provider hostnames
  in `extension/`, constants and language list in step with the backend, and the extension's
  real `BackendConnection` + `PcmEncoder` code run in Node against the real FastAPI backend
  over a real socket (37 frames in, subtitles + 24,000 bytes of audio back, wrong token fatal)._
  _Manual checks still required (README → "Load the extension"):_
  1. _`chrome://extensions` → Load unpacked → `extension/`: no errors on the card or in the
     service worker console._
  2. _Popup: consent notice blocks everything until accepted; dark blue/violet theme._
  3. _Start on a tab playing speech (YouTube is fine): badge goes Connecting → Listening, the
     level meter moves, "Audio sent" counts up, and the tab is **still audible**._
  4. _With the backend running the real pipeline: original + translated subtitle lines appear in
     the popup and "Speech received" counts up._
  5. _Audio mode Mute silences the tab; Keep restores it. Changing language mid-run applies to
     the next utterance._
  6. _Stop the backend: badge shows Connecting with a retry message; restart it: Listening again
     without touching the popup._
  7. _Wrong token: Error badge with "Invalid client token" and capture stops (tab audible again)._
  8. _Stop, and closing the captured tab, both end capture and release the tab._
  _Scope notes:_
  - _Translated speech is **received but not played**, and there is no on-page overlay yet — both
    are M9. "Lower while the translation is speaking" therefore has no effect yet; the popup says
    so._
  - _Permissions are `tabCapture`, `offscreen`, `storage`, `activeTab` + host
    `http://127.0.0.1:8765/*`. `scripting` and `https://meet.google.com/*` are deliberately not
    requested until the overlay content script exists (M9). Capture works on whichever tab the
    popup is opened on._
  - _The backend URL is restricted to 127.0.0.1 / localhost because the client token is sent to it._
  - _After loading, pin the extension id with `VOICETRACE_ALLOWED_ORIGINS=["chrome-extension://<id>"]`._
- [x] **M7 — Live Prisma streaming in the pipeline** _(backend done and verified over `/ws` 2026-11-15)_
  _Built before the extension on the user's instruction, so "captured tab" and "overlay" in the
  original wording are replaced by "audio streamed to `/ws`"; showing subtitles in the overlay is
  part of M6/M9._
  Accept: speech streamed to `/ws` yields `transcript_final` with detected language; duplicate
  finals suppressed (test); upstream drop recovers (test).
  _Evidence: real Hindi and Telugu recordings streamed through a running backend returned
  correct-language `transcript_final` messages (`python -m scripts.pipeline_smoke`); offline
  tests cover dedup, STT reconnect after a server close, rejected key, bounded retries._
- [x] **M8 — Translation + Timbre streaming in the pipeline** _(done and verified over `/ws` 2026-11-15)_
  Accept: each final produces `translation` and TTS audio chunks tagged by `message_id`; per-stage
  latency logged; one failing utterance does not kill the session (test).
  _Evidence: 143 offline tests pass (16 in tests/test_pipeline.py, all external services faked).
  Live `pytest -m live tests/test_pipeline.py`: 2 passed. `scripts/pipeline_smoke.py` on
  `hi-IN_test1.ogg` (3 utterances) and `te-IN_test2.ogg` (2–3 utterances): every utterance came
  back with an English subtitle and 24 kHz speech; WAVs saved to
  `tts_output/pipeline_<clip>_en-IN.wav`._
  _Measured (server-side, from transcript arrival): translation 469–1000 ms typical (one 4.2 s
  outlier); TTS first chunk 141–688 ms; transcript → first translated audio 641–1704 ms typical.
  Client-measured, end of speech → first translated audio for the last utterance: 1.1–1.5 s on
  good runs, 3.3–5.0 s on slow ones._
  _Findings to carry into M12:_
  - _**Gnani does not always honour `x-max-speech-s`.** With the header set to 10, 2 of 5 runs
    still returned 20 s of continuous Telugu as one transcript at the end. Mitigation in place:
    the pipeline sends the documented `{"type":"commit"}` when an utterance is open longer than
    cap + 1.5 s (one such run then gave its first subtitle at ~14 s instead of ~22 s)._
  - _**Prisma delivery is sometimes late for reasons outside this code.** Streaming the same clip
    straight to Prisma (no backend) usually returns the first transcript ~0.3 s after the pause,
    but in some runs transcripts arrived 2–8 s late while the reported `latency` stayed ~150 ms.
    Worth raising with Gnani; it sets a floor on end-to-end delay we cannot fix locally._
  - _The same effect makes live tests flaky: `tests/test_timbre.py` (TTS audio sent back through
    Prisma) failed 1 of 4 runs with "Prisma returned no transcript" within its 5 s wait, and one
    direct `prisma_smoke` run printed no segments. Reruns passed. Treat a single red live run
    as a prompt to rerun, not as proof of a regression - and not as a pass either._
  - _A forced 10 s cut can split a word (Telugu: "…ప్రా." / "ప్రాజెక్ట్…"), producing an awkward
    fragment in the translation. Trade-off between delay and sentence integrity; tune
    `PRISMA_MAX_SPEECH_S` in M12._
  - _Speech for utterance N+1 is sent as soon as N's is sent; the client must queue playback
    (M9). There is no backlog cap yet if speech arrives faster than it can be spoken (M12)._
  - _Same-language utterances are subtitled but not spoken (`VOICETRACE_SPEAK_PASSTHROUGH=false`)._
- [ ] **M9 — Playback + subtitles**
  Accept: translated audio plays in order with no overlap; volume + mute work; original/translated
  subtitles, detected language, connection status and history displayed; no feedback loop with
  headphones.
- [ ] **M10 — Full Google Meet test**
  Accept: real two-device Meet call; kn→en and hi→en heard through headphones; end-to-end latency
  measured and recorded; Stop fully tears down.
- [ ] **M11 — WhatsApp Web investigation (separate)**
  Accept: written findings on whether tab capture of WhatsApp Web calls works; compatibility claimed
  only if demonstrated.
- [ ] **M12 — Latency, reliability, demo**
  Accept: latency report (p50/p95 per stage); Timbre v3.0 evaluated; soak test (≥30 min) without
  leaks/crashes; README demo instructions verified from a clean checkout.

---

## 8. Testing & acceptance criteria

Test layout and markers
- `pytest` (default) = **offline**: mocks only, no network, must always pass.
- `pytest -m live` = real Gnani/translation APIs; auto-skipped with a clear reason if credentials are
  missing. A skipped live test never counts as passing a milestone that requires it.
- Fixture audio: short, synthetic or explicitly consented clips only; no real call recordings.

Required coverage (from plan.md)

| Area | How it is tested |
|---|---|
| kn→en, hi→en, te→en, ta→en, en→kn | Live pipeline tests (STT → translate → TTS) per pair + human review of outputs |
| Language detection | Prisma live tests per language assert detected code matches expected |
| Translation accuracy | Fixed reference sentences per pair; reviewed by a human, scored and logged (optionally chrF) |
| TTS audio quality | Output decodes, correct sample rate, non-silent, duration plausible; human listen check |
| WebSocket disconnects | Client drop, upstream Prisma/Timbre drop, reconnect + session continuity |
| Audio playback | Ordered, non-overlapping queue; volume/mute (manual + JS unit test of queue logic) |
| Duplicate transcript prevention | Repeated/overlapping finals processed exactly once |
| Latency | Per-stage timestamps (capture→final, translate, TTS first byte, playback start); p50/p95 report |
| Audio processing | Resampling 48k→16k accuracy, Int16 conversion, framing, buffer caps |
| Security | No secrets in `extension/`; bad token / bad origin rejected; oversized frames rejected |

Definition of done for any change
1. Offline `pytest` green.
2. Relevant `live` tests run and pass when the milestone requires real APIs (or the gap is reported).
3. Manual extension check performed for UI/audio changes, with what was checked stated.
4. README checklist and this file's milestone status updated honestly.

---

## 9. Commands (fill in as they become real)

```powershell
py -3.11 -m venv .venv; .\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
uvicorn backend.main:app --host 127.0.0.1 --port 8765 --reload
pytest                # offline
pytest -m live        # real APIs, needs .env
python -m scripts.prisma_smoke tests/fixtures/audio/local/kn-IN_commons_i_edit_kannada_wikipedia.wav
python -m scripts.timbre_smoke      # writes tts_output/*.wav (git-ignored)
python -m scripts.translation_smoke # five language pairs through the configured provider
python -m scripts.generate_client_token   # once: creates VOICETRACE_CLIENT_TOKEN in .env
python -m scripts.ws_smoke          # needs the backend running; exercises /ws over a real socket
python -m scripts.pipeline_smoke    # needs the backend running; real recordings → subtitles + WAV
node --test "tests/extension/*.test.js"   # extension JavaScript unit tests (also run by pytest)
```
Bash equivalents: `.venv/Scripts/python.exe -m pytest` etc.
Load extension: `chrome://extensions` → Developer mode → Load unpacked → `extension/`.

## 10. Current environment snapshot (2026-11-15)

- Git repo initialised (nothing committed). `.venv` on Python 3.11.9 with pinned requirements.
- `.env` exists but is empty. Env var names: `GNANI_API_KEY` (see `.env.example` for the rest).
- Test clips (CC BY-SA, from Wikimedia Commons) in git-ignored `tests/fixtures/audio/local/`.
- Python 3.11.9 (default) and 3.14 installed; Git 2.54; Node 24; Chrome 157.
- Credentials in `.env`: `GNANI_API_KEY`, `GROQ_API_KEY` and a generated
  `VOICETRACE_CLIENT_TOKEN` are set.

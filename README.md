# VoiceTrace AI

Hear the other side of a Google Meet call in your own language. A Chrome extension captures the
call audio, a local Python backend transcribes it (Gnani Prisma v3.0), translates it and speaks
it back (Gnani Timbre). Full specification: [plan.md](plan.md). Working rules, architecture and
the detailed milestone checklist: [CLAUDE.md](CLAUDE.md).

## Status

| Milestone | State |
|---|---|
| M1 Project structure, dependencies, configuration | Done |
| M2 Gnani Prisma speech-to-text on real audio | Done — verified live on Hindi, Telugu and Kannada clips (accuracy not yet scored against reference texts) |
| M3 Gnani Timbre text-to-speech | Done — verified live for English (Kaveri) and Kannada (Saanvi); 24 kHz mono 16-bit PCM |
| M4 Translation provider (Groq) | Done — verified live on all five pairs; into-English output reviewed. Known limits: English→Kannada numbers unreliable; Groq free tier ≈ 12 translations/minute |
| M5 Local backend WebSocket server + transport protocol | Done — verified over a real socket |
| M6 Chrome extension (capture + connect) | Code written and covered by automated tests. **Not yet tried in a real browser** — follow "Load the extension" below |
| M7 Speech recognition in the live pipeline | Done (backend) — verified by streaming recordings through `/ws` |
| M8 Translation + speech in the live pipeline | Done — real subtitles and translated speech returned over `/ws`. Known issue: Gnani sometimes delivers transcripts several seconds late |
| M9 – M12 | Not started |

The backend works end to end: audio streamed to its WebSocket comes back as original
subtitles, translated subtitles and translated speech. The Chrome extension can capture a
tab's audio and stream it to the backend, and shows the subtitles in its popup; it does not
play the translated speech or draw subtitles on the page yet.

## Setup (Windows PowerShell)

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env   # skip if .env already exists; then set GNANI_API_KEY in it
```

`GROQ_API_KEY` (from https://console.groq.com/keys) is used for translation; transcript text is
sent to Groq. Set `TRANSLATION_PROVIDER=mock` to work offline — mock output is tagged `[MOCK]`
and is not a translation.

`GNANI_API_KEY` is your key from the Gnani / Vachana console. It stays in `.env` (git-ignored)
and is only ever sent to Gnani as the `x-api-key-id` header.

## Run

```powershell
uvicorn backend.main:app --host 127.0.0.1 --port 8765   # then open http://127.0.0.1:8765/health
pytest                 # offline tests (local test double, no network)
pytest -m live         # real Gnani API; skipped with a reason if the key or audio is missing
```

## Verify Prisma with real audio

```powershell
python -m scripts.prisma_smoke tests\fixtures\audio\local\kn-IN_commons_i_edit_kannada_wikipedia.wav
python -m scripts.prisma_smoke my_recording.wav --expected-lang hi-IN --expected-text "exact words spoken"
```

The script streams the file at real-time speed and reports authentication, connection, the
original transcript, the detected language, accuracy (WER/CER when you give a reference text)
and latency. It never substitutes canned output: with no key it stops with `CANNOT RUN`.

Any WAV/FLAC/OGG-Vorbis/MP3 speech file works; it is converted to 16 kHz mono 16-bit PCM.
See [tests/fixtures/audio/README.md](tests/fixtures/audio/README.md) for naming conventions.

## Verify Timbre speech output

```powershell
python -m scripts.timbre_smoke                                   # English + Kannada samples
python -m scripts.timbre_smoke --lang hi-IN --text "नमस्ते, आप कैसे हैं?"
```

Writes playable WAV files to `tts_output/` (git-ignored), reports format and latency, and sends
the audio back through Prisma as an intelligibility check (`--no-stt` to skip). Listen to the
files yourself to judge voice quality.

## Verify translation

```powershell
python -m scripts.translation_smoke                       # kn/hi/te/ta → en and en → kn
python -m scripts.translation_smoke --pair en-IN:ta-IN --text "See you at 5 pm"
```

Prints each source sentence with its translation and latency. Quality is not scored
automatically — read the output. The Groq free tier allows about 12 translations a minute, so
running this repeatedly produces rate-limit retries.

## Verify the WebSocket transport

```powershell
python -m scripts.generate_client_token      # once; writes VOICETRACE_CLIENT_TOKEN to .env
uvicorn backend.main:app --host 127.0.0.1 --port 8765
python -m scripts.ws_smoke --audio tests\fixtures\audio\local\hi-IN_test1.ogg   # second terminal
```

Checks origin and token rejection, the handshake, ping, real-time audio streaming and clean
shutdown over a real socket. The message protocol is documented at the top of
[backend/protocol.py](backend/protocol.py).

## Verify the whole pipeline

```powershell
uvicorn backend.main:app --host 127.0.0.1 --port 8765
python -m scripts.pipeline_smoke                               # second terminal
python -m scripts.pipeline_smoke my_clip.wav --target-lang kn-IN
```

Streams the Hindi and Telugu test recordings through `/ws` at real-time speed, prints each
original and translated subtitle as it arrives, saves the translated speech to
`tts_output/pipeline_<clip>_<lang>.wav` and reports latency per stage. `/health` shows
`"pipeline": "speech"` when all keys are present, `"transport_only"` otherwise.

## Load the extension

Needs Chrome 116 or newer, and the backend running (`uvicorn backend.main:app --host 127.0.0.1 --port 8765`).

1. Open `chrome://extensions`, switch on **Developer mode**, click **Load unpacked** and choose
   the `extension` folder. Pin "VoiceTrace AI" to the toolbar.
2. Get the client token: `python -m scripts.generate_client_token --show`.
3. Open a tab that plays speech (a Google Meet call, or any video for a first test). Click the
   VoiceTrace AI icon **on that tab**, read and accept the notice, open **Connection** and paste
   the token.
4. Choose the language to translate into and press **Start translation**.

What you should see: the badge changes to **Listening**, the level meter moves with the audio,
"Audio sent" counts up, you can still hear the tab, and after each sentence the original and
translated text appear in the popup. Press **Stop translation** to end.

| If you see | It means |
|---|---|
| Error: "Invalid client token" | The token in the popup does not match the backend's `.env`. |
| Connecting: "Cannot reach the backend… Retrying" | The backend is not running. It reconnects by itself once it is. |
| "The backend is not processing audio" | The backend started without `GNANI_API_KEY` or `GROQ_API_KEY`. |
| "Chrome refused to capture this tab" | Open the popup on the tab you want and press Start there. Chrome's own pages cannot be captured. |
| No sound from the tab | "Original call audio" is set to Mute. |

Optional hardening once it works: copy the extension's ID from `chrome://extensions` into `.env` as
`VOICETRACE_ALLOWED_ORIGINS=["chrome-extension://<id>"]` so only this extension can connect.

Automated checks for the extension (no browser needed):

```powershell
node --test "tests/extension/*.test.js"    # audio conversion, protocol and connection logic
pytest tests/test_extension.py              # the above, plus manifest/secret checks and a run
                                            # of the extension's client code against the backend
```

## Layout

```
backend/config.py           settings from .env, Prisma language codes
backend/main.py             FastAPI app, /health
backend/audio_processor.py  decode, downmix, resample, Int16, 1,024-byte framing
backend/gnani_prisma.py     Prisma streaming STT WebSocket client
backend/gnani_timbre.py     Timbre realtime TTS WebSocket client
backend/translation_provider.py  TranslationProvider interface, Groq adapter, mock
backend/protocol.py         every /ws message, limits and close codes
backend/websocket_manager.py  connection lifecycle: origin, token, receive loop, teardown
backend/session_manager.py  session and message ids, counters
backend/audio_stream.py     ordered delivery of subtitles and translated audio to the client
backend/pipeline.py         the live pipeline: Prisma → translation → Timbre, per session
scripts/prisma_smoke.py     live smoke test with real audio
scripts/timbre_smoke.py     live speech synthesis to WAV
scripts/translation_smoke.py  live translation of sample sentences
scripts/ws_smoke.py         /ws checks against a running backend
scripts/pipeline_smoke.py   recordings through the live pipeline: subtitles, WAV, latency
scripts/generate_client_token.py  creates the local extension ↔ backend token
tests/                      offline tests + live tests (marker `live`)
extension/manifest.json     Manifest V3: tabCapture, offscreen, storage, activeTab
extension/popup.*           consent, language, start/stop, audio mode, status
extension/background.js     service worker: capture permission flow, offscreen document
extension/offscreen.*       audio engine: capture, pass-through, backend connection
extension/pcm-worklet.js    audio thread: 16 kHz mono 16-bit frames
extension/lib/              pure logic shared with the unit tests
tests/extension/            JavaScript unit tests
```

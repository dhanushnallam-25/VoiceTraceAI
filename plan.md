# VOICETRACE AI — COMPLETE IMPLEMENTATION SPECIFICATION

You are the lead software architect and senior AI engineer responsible for building VoiceTrace AI.

Build a complete, modular, production-minded prototype for real-time multilingual audio translation during online calls.

Do not build just a UI mockup. Build working integrations, testable modules and an executable application.

## PROJECT OBJECTIVE

VoiceTrace AI allows a person participating in a Google Meet or WhatsApp Web call to hear incoming speech translated into their preferred language.

Example:
- Person A speaks Kannada.
- Person B speaks Hindi.
- User selects English.
- VoiceTrace detects the incoming language, transcribes it, translates it and generates English speech.
- The user hears translated speech through their headphones.

Initial scope: translation for the local user only.

## TECHNICAL STACK

Frontend:
- Chrome Extension Manifest V3
- JavaScript
- HTML
- CSS
- Chrome tabCapture API
- Web Audio API

Backend:
- Python 3.11+
- FastAPI
- WebSockets
- asyncio
- NumPy
- soundfile

AI:
- Gnani Prisma v3.0 for speech recognition
- Gnani Timbre v2.5 initially for speech generation
- Evaluate Timbre v3.0
- Separate translation provider
- Evaluate Gnani Evon 30B if a suitable inference endpoint is available

Infrastructure:
- Python virtual environment
- .env configuration
- Git
- pytest

## GNANI API CONFIGURATION

Use the following documented endpoints:

Prisma:
wss://api.vachana.ai/stt/v3/stream

Required headers:
- x-api-key-id
- model=prisma-v3.0
- language_code=indic-auto
- x-sample-rate=16000

Use raw mono 16-bit PCM audio.

Read:
https://docs.gnani.ai/api/STT/stt-websocket

Prisma model documentation:
https://docs.gnani.ai/api/STT/models/prisma-v3

Timbre:
wss://api.vachana.ai/api/v1/tts

Authentication:
X-API-Key-ID

Use the documented realtime synthesis request structure.

Initially use:
- Model: timbre-v2.5
- Voice: a verified voice from the model's voice catalog
- Language: dynamically selected target language
- Audio: PCM or WAV suitable for browser playback

Read:
https://docs.gnani.ai/api/TTS/tts-websocket

Do not invent API endpoints, request fields or response formats.

Read the official documentation before implementing integrations.

API keys must be stored in environment variables and must never be exposed to the browser extension.

## TRANSLATION PROVIDER

Prisma provides transcription, not translation.

Timbre provides speech generation, not translation.

Implement a separate TranslationProvider abstraction.

Requirements:
- Accept source text.
- Accept detected source language.
- Accept target language.
- Return translated text.
- Preserve meaning and conversational tone.
- Handle code-mixed Indian-language speech.
- Support errors, timeouts and retries.

Evaluate Evon 30B, but do not assume that a Hugging Face model listing provides an API endpoint or that Gnani API credentials provide Evon inference access.

If Evon cannot be accessed, implement an adapter for another verified translation provider.

Keep translation configurable.

## ARCHITECTURE

Chrome Extension
→ Browser audio capture
→ PCM audio processing
→ WebSocket
→ FastAPI backend
→ Prisma streaming STT
→ Language detection
→ Translation provider
→ Timbre streaming TTS
→ Audio response WebSocket
→ Chrome audio playback

Use sentence/utterance-level processing initially.

Maintain session IDs and message IDs.

Avoid processing incomplete or duplicate transcript segments.

Handle audio queues and prevent overlapping playback.

Prevent audio feedback loops.

## FRONTEND REQUIREMENTS

Create:
1. Chrome extension popup.
2. Floating VoiceTrace overlay.
3. Language selection.
4. Start translation.
5. Stop translation.
6. Live original subtitles.
7. Translated subtitles.
8. Detected language.
9. Audio volume control.
10. Mute control.
11. Connection status.
12. Translation history.

Support these languages initially:
- English
- Kannada
- Hindi
- Telugu
- Tamil
- Malayalam
- Marathi
- Gujarati
- Bengali
- Punjabi

Use actual supported language codes from Gnani documentation.

Build a professional dark interface with blue and violet accents.

## BACKEND MODULES

Create separate modules:

- main.py
- websocket_manager.py
- audio_processor.py
- gnani_prisma.py
- translation_provider.py
- gnani_timbre.py
- audio_stream.py
- session_manager.py
- config.py

Use asynchronous processing wherever appropriate.

Implement:
- API authentication
- WebSocket lifecycle management
- Audio buffering
- Resampling
- Speech segmentation
- Language detection
- Translation
- TTS generation
- Audio chunk streaming
- Error recovery
- Logging

## PROJECT STRUCTURE

Create:

VoiceTrace-AI/
│
├── extension/
│   ├── manifest.json
│   ├── background.js
│   ├── content.js
│   ├── popup.html
│   ├── popup.js
│   ├── overlay.js
│   └── styles.css
│
├── backend/
│   ├── main.py
│   ├── websocket_manager.py
│   ├── audio_processor.py
│   ├── gnani_prisma.py
│   ├── translation_provider.py
│   ├── gnani_timbre.py
│   ├── audio_stream.py
│   ├── session_manager.py
│   └── config.py
│
├── tests/
│   ├── test_prisma.py
│   ├── test_translation.py
│   ├── test_timbre.py
│   ├── test_audio.py
│   └── test_integration.py
│
├── docs/
│   └── architecture.md
│
├── .env.example
├── .gitignore
├── requirements.txt
├── CLAUDE.md
└── README.md

You may modify this structure when technically justified.

## DEVELOPMENT MILESTONES

Do not attempt to implement everything without testing.

MILESTONE 1:
Create project structure, dependencies and configuration.

MILESTONE 2:
Test Gnani Prisma independently with a real audio sample.

MILESTONE 3:
Test Gnani Timbre independently and generate playable speech.

MILESTONE 4:
Implement and test translation provider.

MILESTONE 5:
Build Chrome Extension and capture browser-tab audio.

MILESTONE 6:
Connect extension to FastAPI using WebSockets.

MILESTONE 7:
Connect Prisma streaming transcription.

MILESTONE 8:
Connect translation and Timbre streaming synthesis.

MILESTONE 9:
Implement translated audio playback and subtitles.

MILESTONE 10:
Test complete Google Meet integration.

MILESTONE 11:
Investigate WhatsApp Web compatibility separately.

MILESTONE 12:
Optimize latency, reliability and prepare final demonstration.

## IMPORTANT ENGINEERING RULES

- Never expose API credentials in frontend files.
- Never fake successful API responses.
- Mark mock providers clearly.
- Use real API integrations when credentials are available.
- Build graceful fallback behavior.
- Do not store call recordings by default.
- Handle missing credentials with useful errors.
- Do not bypass platform restrictions.
- Obtain appropriate consent for audio processing.
- Do not claim WhatsApp compatibility without testing.
- Do not claim speaker identification from mixed audio.
- Do not claim a milestone is complete unless its tests pass.

## TESTING REQUIREMENTS

Test:
- Kannada to English.
- Hindi to English.
- Telugu to English.
- Tamil to English.
- Marathi to English.
- Gujarati to English.
- Bengali to English.
- Punjabi to English.
- English to Kannada.
- Language detection.
- Translation accuracy.
- TTS audio quality.
- WebSocket disconnects.
- Audio playback.
- Duplicate transcript prevention.
- Latency measurements.

Use mock providers for offline development.

## FINAL DELIVERABLE

The final application must allow a user to:

1. Open Google Meet in Chrome.
2. Activate VoiceTrace AI.
3. Select their preferred language.
4. Start translation.
5. Hear incoming participants speaking in their selected language through headphones.
6. View original and translated subtitles.
7. Stop translation whenever required.

Google Meet is the first priority. WhatsApp Web is the second platform.

## HOW TO WORK

First inspect the existing repository and environment.

Then:
1. Explain the architecture.
2. Create the project structure.
3. Identify required API credentials.
4. Implement Milestone 1.
5. Test it.
6. Report completed work and failures.
7. Proceed to the next milestone.

Do not overwrite existing project files without inspecting them.

Maintain a clear implementation checklist and update README.md as the project evolves.

Your goal is a functioning end-to-end multilingual call translation prototype, not a presentation-only application.
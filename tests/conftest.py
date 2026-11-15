"""Shared fixtures.

`FakePrismaServer` is a TEST DOUBLE: a local WebSocket server that speaks the documented Prisma
streaming protocol so the client can be exercised offline. It is never used outside tests and
its canned transcripts are not evidence that the real API works — only `pytest -m live` and
`scripts/prisma_smoke.py` talk to Gnani.
"""
from __future__ import annotations

import http
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import AsyncIterator

import pytest
import pytest_asyncio
from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosed

FAKE_KEY = "test-key-not-a-real-credential"
AUDIO_DIR = Path(__file__).parent / "fixtures" / "audio"


@dataclass
class FakePrismaServer:
    url: str = ""
    valid_key: str = FAKE_KEY
    transcript_text: str = "[FAKE] canned transcript"
    detected_language_code: str | None = "kn-IN"
    duplicate_transcripts: bool = False
    error_on_commit: bool = False
    close_after_connected: int | None = None  # close code to send right after `connected`
    # Pipeline tests: emit `speech_start` + the next scripted transcript every N audio bytes.
    auto_transcript_every_bytes: int | None = None
    scripted: list[tuple[str, str | None]] = field(default_factory=list)  # (text, detected language)
    close_after_auto_transcripts: int | None = None  # then close with 1001, like the 15-minute cap
    connections: int = 0
    emitted: int = 0
    # Watchdog test: announce speech on the first audio frame and never cut it by itself, like
    # the live runs where x-max-speech-s was not applied. Only a client `commit` ends it.
    speech_start_on_first_audio: bool = False
    handshake_headers: list[dict[str, str]] = field(default_factory=list)
    frame_sizes: list[int] = field(default_factory=list)
    commits: int = 0

    def process_request(self, connection: ServerConnection, request):  # noqa: ANN001
        if request.headers.get("x-api-key-id") != self.valid_key:
            return connection.respond(http.HTTPStatus.UNAUTHORIZED, "invalid api key\n")
        return None

    async def handler(self, ws: ServerConnection) -> None:
        headers = {k.lower(): v for k, v in ws.request.headers.raw_items()}
        self.handshake_headers.append(headers)
        self.connections += 1
        received = 0
        sent_here = 0
        if "language_code" not in headers:
            await ws.send(json.dumps({"type": "error", "message": "language_code is required"}))
            await ws.close(1008, "bad handshake")
            return
        await ws.send(json.dumps({
            "type": "connected",
            "message": "STT service ready — VAD service connected",
            "request_id": "fake-req",
            "config": {
                "sample_rate": int(headers.get("x-sample-rate", "16000")),
                "chunk_size": 512,
                "language_code": headers["language_code"],
                "format": headers.get("format", "verbatim"),
            },
        }))
        if self.close_after_connected is not None:
            await ws.close(self.close_after_connected, "session limit")
            return
        segment = 0
        try:
            async for message in ws:
                if isinstance(message, bytes):
                    if self.speech_start_on_first_audio and not self.frame_sizes:
                        await ws.send(json.dumps({"type": "speech_start", "utterance_id": "utt-1"}))
                    self.frame_sizes.append(len(message))
                    received += len(message)
                    if self.auto_transcript_every_bytes and received >= self.auto_transcript_every_bytes:
                        received = 0
                        if self.emitted < len(self.scripted):
                            text, language = self.scripted[self.emitted]
                            self.emitted += 1
                            sent_here += 1
                            await ws.send(json.dumps({"type": "speech_start", "utterance_id": f"utt-{self.emitted}"}))
                            auto: dict[str, object] = {
                                "type": "transcript", "text": text, "audio_duration_ms": 1000.0,
                                "segment_id": f"fake-{self.connections}-seg-{self.emitted}",
                                "segment_index": self.emitted, "latency": 120, "is_final": True,
                            }
                            if language:
                                auto["detected_language_code"] = language
                            await ws.send(json.dumps(auto))
                            if self.close_after_auto_transcripts and sent_here >= self.close_after_auto_transcripts:
                                await ws.close(1001, "session limit")
                                return
                    continue
                if json.loads(message).get("type") != "commit":
                    continue
                self.commits += 1
                if self.error_on_commit:
                    await ws.send(json.dumps({"type": "error", "message": "utterance failed"}))
                    continue
                segment += 1
                await ws.send(json.dumps({"type": "processing"}))
                frame: dict[str, object] = {
                    "type": "transcript",
                    "text": self.transcript_text,
                    "audio_duration_ms": 2340.0,
                    "segment_id": f"fake-req-seg-{segment}",
                    "segment_index": segment,
                    "latency": 380,
                    "utterance_id": f"utt-{segment}",
                    "is_final": True,
                }
                if self.detected_language_code:
                    frame["detected_language_code"] = self.detected_language_code
                for _ in range(2 if self.duplicate_transcripts else 1):
                    await ws.send(json.dumps(frame))
        except ConnectionClosed:
            pass


@pytest_asyncio.fixture
async def fake_prisma() -> AsyncIterator[FakePrismaServer]:
    fake = FakePrismaServer()
    async with serve(fake.handler, "127.0.0.1", 0, process_request=fake.process_request) as server:
        port = server.sockets[0].getsockname()[1]
        fake.url = f"ws://127.0.0.1:{port}/stt/v3/stream"
        yield fake


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    """Remove every variable Settings reads so tests do not depend on the developer's shell."""
    for name in (
        "GNANI_API_KEY", "PRISMA_WS_URL", "PRISMA_MODEL", "PRISMA_LANGUAGE_CODE", "PRISMA_FORMAT",
        "PRISMA_MIN_SILENCE_MS", "PRISMA_CONNECT_TIMEOUT_S", "PRISMA_MAX_SPEECH_S",
        "PRISMA_IDLE_TIMEOUT_S", "VOICETRACE_SPEAK_PASSTHROUGH", "TIMBRE_WS_URL", "TIMBRE_MODEL",
        "TIMBRE_SAMPLE_RATE", "TIMBRE_SPEED", "TIMBRE_VOICES", "TRANSLATION_PROVIDER", "TRANSLATION_TIMEOUT_S",
        "TRANSLATION_MAX_RETRIES", "GROQ_API_KEY", "GROQ_MODEL", "GROQ_BASE_URL", "GROQ_REASONING_EFFORT", "VOICETRACE_HOST", "VOICETRACE_PORT",
        "VOICETRACE_CLIENT_TOKEN", "VOICETRACE_ALLOWED_ORIGINS", "VOICETRACE_HELLO_TIMEOUT_S",
        "VOICETRACE_MAX_SESSIONS", "LOG_LEVEL",
    ):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def live_audio_files() -> list[Path]:
    """Real speech clips for live tests (see tests/fixtures/audio/README.md)."""
    if not AUDIO_DIR.is_dir():
        return []
    extensions = {".wav", ".flac", ".ogg", ".mp3"}
    return sorted(p for p in AUDIO_DIR.rglob("*") if p.suffix.lower() in extensions)

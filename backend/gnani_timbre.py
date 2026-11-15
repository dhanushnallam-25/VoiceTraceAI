"""Gnani Timbre realtime text-to-speech client.

Implements https://docs.gnani.ai/api/TTS/tts-websocket (read 2026-11-15):

* Endpoint `wss://api.vachana.ai/api/v1/tts`, auth via the `X-API-Key-ID` upgrade header.
* One JSON synthesis request at a time: `text`, `voice`, `model`, `language`, `speed`,
  `audio_config {sample_rate, num_channels, sample_width, encoding, container}`
  ("Request Parameters").
* Server frames ("Server Messages"): `start` → `audio` (`data.audio` base64, `data.chunk_index`,
  `data.is_final`) … → `complete` (`data.is_final: true`, empty audio) | `error` (`message`).
  The connection stays open after a recoverable error and can be reused.

We request `container=raw` + `encoding=linear_pcm`: headerless mono 16-bit little-endian PCM at
the sample rate we asked for, which can be forwarded chunk by chunk and played with Web Audio.

Observed on the live API (2026-11-15), beyond what the docs state — handled defensively:
* After the documented `complete` (with `data`), a second frame
  `{"type":"complete","message":"Streaming completed","request_id":…}` follows. It must be
  consumed or it would be mistaken for the end of the next request.
* Validation errors (unknown voice, bad sample rate, empty text) arrive as a single `error`
  frame with no preceding `start`; nothing else follows.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidStatus, InvalidURI

from backend.config import (
    TIMBRE_AUTO_LANGUAGE,
    TIMBRE_LANGUAGES,
    TIMBRE_MODELS,
    TIMBRE_SAMPLE_RATES,
    TIMBRE_V25_DEFAULT_VOICES,
    Settings,
)

logger = logging.getLogger("voicetrace.timbre")

_TRAILING_COMPLETE_WAIT_S = 0.5


# --------------------------------------------------------------------------- errors


class TimbreError(Exception):
    retryable = False


class TimbreAuthError(TimbreError):
    def __init__(self, status_code: int) -> None:
        super().__init__(
            f"Gnani rejected the API key for TTS (HTTP {status_code}). Check GNANI_API_KEY in .env."
        )
        self.status_code = status_code


class TimbreConnectionError(TimbreError):
    """Network failure, timeout, or the socket closing before a request finished."""

    def __init__(self, message: str, *, retryable: bool = True, status_code: int | None = None):
        super().__init__(message)
        self.retryable = retryable
        self.status_code = status_code


class TimbreSynthesisError(TimbreError):
    """The server answered a request with an `error` frame. The connection is still usable."""


class TimbreProtocolError(TimbreError):
    """The server sent something the documented protocol does not describe."""


# --------------------------------------------------------------------------- config / results


@dataclass(frozen=True)
class TimbreConfig:
    api_key: str = field(repr=False)
    url: str = "wss://api.vachana.ai/api/v1/tts"
    model: str = "timbre-v2.5"
    sample_rate: int = 24_000
    speed: float = 1.0
    voices: dict[str, str] = field(default_factory=dict)  # per-language overrides
    connect_timeout_s: float = 10.0
    first_chunk_timeout_s: float = 15.0
    chunk_timeout_s: float = 10.0

    def __post_init__(self) -> None:
        if not self.api_key:
            raise ValueError("TimbreConfig.api_key is empty")
        if self.model not in TIMBRE_MODELS:
            raise ValueError(f"model must be one of {TIMBRE_MODELS}")
        if self.sample_rate not in TIMBRE_SAMPLE_RATES:
            raise ValueError(f"sample_rate must be one of {TIMBRE_SAMPLE_RATES}")
        if not 0.85 <= self.speed <= 1.15:
            raise ValueError("speed must be between 0.85 and 1.15")

    @classmethod
    def from_settings(cls, settings: Settings, **overrides: Any) -> "TimbreConfig":
        values: dict[str, Any] = {
            "api_key": settings.require_gnani_api_key(),
            "url": settings.timbre_ws_url,
            "model": settings.timbre_model,
            "sample_rate": settings.timbre_sample_rate,
            "speed": settings.timbre_speed,
            "voices": dict(settings.timbre_voices),
        }
        values.update(overrides)
        return cls(**values)

    def voice_for(self, language: str) -> str:
        """Configured override, else the documented timbre-v2.5 default for the language."""
        if language in self.voices:
            return self.voices[language]
        if self.model == "timbre-v2.5" and language in TIMBRE_V25_DEFAULT_VOICES:
            return TIMBRE_V25_DEFAULT_VOICES[language]
        raise ValueError(
            f"no default voice for language {language!r} on {self.model}; pass voice= or set TIMBRE_VOICES"
        )

    def build_request(self, text: str, language: str, voice: str | None = None) -> dict[str, Any]:
        """The documented synthesis message, field for field."""
        if not text or not text.strip():
            raise ValueError("text to synthesise is empty")
        if language != TIMBRE_AUTO_LANGUAGE and language not in TIMBRE_LANGUAGES:
            raise ValueError(
                f"unsupported Timbre language {language!r}; supported: {sorted(TIMBRE_LANGUAGES)} or 'auto'"
            )
        return {
            "text": text,
            "voice": voice or self.voice_for(language),
            "model": self.model,
            "language": language,
            "speed": self.speed,
            "audio_config": {
                "sample_rate": self.sample_rate,
                "num_channels": 1,
                "sample_width": 2,
                "encoding": "linear_pcm",
                "container": "raw",
            },
        }


@dataclass
class TimbreRequestStats:
    """Filled in while a request streams; read it from `client.last_stats`."""

    voice: str
    language: str
    sample_rate: int
    request_id: str | None = None
    chunk_count: int = 0
    audio_bytes: int = 0
    first_chunk_ms: float | None = None  # request sent → first audio bytes
    total_ms: float | None = None  # request sent → `complete`
    completed: bool = False

    @property
    def audio_duration_s(self) -> float:
        return self.audio_bytes / 2 / self.sample_rate


@dataclass(frozen=True)
class TimbreAudio:
    """A fully collected utterance: mono Int16 LE PCM at `stats.sample_rate`."""

    pcm: bytes = field(repr=False)
    stats: TimbreRequestStats

    @property
    def sample_rate(self) -> int:
        return self.stats.sample_rate

    @property
    def duration_s(self) -> float:
        return self.stats.audio_duration_s


# --------------------------------------------------------------------------- client


class TimbreClient:
    """One Timbre connection, reusable for sequential requests.

        async with TimbreClient(config) as tts:
            async for pcm in tts.stream("Hello", "en-IN"):   # raw PCM chunks as they arrive
                ...
            audio = await tts.synthesize("ನಮಸ್ಕಾರ", "kn-IN")   # or collect the whole utterance

    Only one request runs at a time (the docs require it); concurrent callers queue on a lock.
    """

    def __init__(self, config: TimbreConfig) -> None:
        self._config = config
        self._ws: ClientConnection | None = None
        self._lock = asyncio.Lock()
        self.connect_duration_s: float | None = None
        self.last_stats: TimbreRequestStats | None = None

    async def __aenter__(self) -> "TimbreClient":
        await self.connect()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.close()

    @property
    def is_open(self) -> bool:
        return self._ws is not None and self._ws.close_code is None

    async def connect(self) -> None:
        if self.is_open:
            return
        cfg = self._config
        started = time.monotonic()
        try:
            self._ws = await connect(
                cfg.url,
                additional_headers={"X-API-Key-ID": cfg.api_key},
                open_timeout=cfg.connect_timeout_s,
                max_size=8 << 20,
            )
        except InvalidStatus as exc:
            status = exc.response.status_code
            if status in (401, 403):
                raise TimbreAuthError(status) from exc
            raise TimbreConnectionError(
                f"Timbre refused the WebSocket handshake with HTTP {status}",
                retryable=status == 429 or status >= 500,
                status_code=status,
            ) from exc
        except InvalidURI as exc:
            raise TimbreConnectionError(f"invalid TIMBRE_WS_URL: {exc}", retryable=False) from exc
        except (TimeoutError, OSError, InvalidHandshake) as exc:
            raise TimbreConnectionError(
                f"could not connect to Timbre: {type(exc).__name__}: {exc}"
            ) from exc
        self.connect_duration_s = time.monotonic() - started
        logger.info("timbre connected model=%s connect_ms=%.0f", cfg.model, self.connect_duration_s * 1000)

    async def close(self) -> None:
        if self._ws is not None and self._ws.close_code is None:
            await self._ws.close()

    async def _recv(self, ws: ClientConnection, timeout: float) -> dict[str, Any]:
        try:
            raw = await asyncio.wait_for(ws.recv(), timeout=timeout)
        except TimeoutError as exc:
            raise TimbreConnectionError(f"Timbre sent nothing for {timeout:.0f}s") from exc
        except ConnectionClosed as exc:
            raise TimbreConnectionError(
                f"Timbre connection closed mid-request (code {ws.close_code}, reason {ws.close_reason!r})"
            ) from exc
        if isinstance(raw, bytes):
            raise TimbreProtocolError("unexpected binary frame from Timbre")
        try:
            message = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise TimbreProtocolError(f"non-JSON frame from Timbre: {exc}") from exc
        if not isinstance(message, dict) or not isinstance(message.get("type"), str):
            raise TimbreProtocolError("Timbre frame has no string `type` field")
        return message

    async def stream(
        self, text: str, language: str, voice: str | None = None
    ) -> AsyncIterator[bytes]:
        """Synthesise `text`, yielding raw PCM chunks (always whole 16-bit samples) as they arrive.

        Raises TimbreSynthesisError if the server rejects the request (connection stays open) and
        TimbreConnectionError on timeouts / disconnects (connection is closed; reconnect to retry).
        """
        cfg = self._config
        request = cfg.build_request(text, language, voice)  # validate before taking the lock
        async with self._lock:
            await self.connect()
            ws = self._ws
            assert ws is not None
            stats = TimbreRequestStats(
                voice=request["voice"], language=language, sample_rate=cfg.sample_rate
            )
            self.last_stats = stats
            clean = False  # True once the stream is positioned at a request boundary
            sent_at = time.monotonic()
            try:
                try:
                    await ws.send(json.dumps(request, ensure_ascii=False))
                except ConnectionClosed as exc:
                    raise TimbreConnectionError("Timbre connection closed before the request was sent") from exc

                started = False
                carry = b""
                while True:
                    timeout = cfg.chunk_timeout_s if stats.chunk_count else cfg.first_chunk_timeout_s
                    message = await self._recv(ws, timeout)
                    kind = message["type"]
                    data = message.get("data") if isinstance(message.get("data"), dict) else None

                    if kind == "error":
                        clean = True
                        raise TimbreSynthesisError(_short(str(message.get("message") or "unknown error")))
                    if kind == "start":
                        started = True
                        stats.request_id = message.get("request_id")
                        continue
                    if kind == "audio" and data is not None:
                        started = True
                        chunk = _decode_audio(data.get("audio"))
                        if chunk:
                            if stats.first_chunk_ms is None:
                                stats.first_chunk_ms = (time.monotonic() - sent_at) * 1000
                            stats.chunk_count += 1
                            stats.audio_bytes += len(chunk)
                            chunk = carry + chunk
                            cut = len(chunk) - (len(chunk) % 2)
                            carry = chunk[cut:]
                            if cut:
                                yield chunk[:cut]
                        continue
                    if kind == "complete":
                        if not started:
                            continue  # stale trailer from a previous request
                        stats.total_ms = (time.monotonic() - sent_at) * 1000
                        stats.completed = True
                        if data is not None:
                            await self._swallow_trailing_complete(ws)
                        clean = True
                        break
                    logger.debug("ignoring timbre frame type=%s", kind)

                if carry:
                    raise TimbreProtocolError("Timbre audio ended on half a 16-bit sample")
                if stats.audio_bytes == 0:
                    raise TimbreSynthesisError("Timbre completed without sending any audio")
                logger.info(
                    "timbre done voice=%s lang=%s chunks=%d audio_s=%.2f first_chunk_ms=%.0f total_ms=%.0f",
                    stats.voice, language, stats.chunk_count, stats.audio_duration_s,
                    stats.first_chunk_ms or -1, stats.total_ms or -1,
                )
            finally:
                if not clean:
                    # Abandoned or broken mid-stream: leftover frames would corrupt the next
                    # request, so drop the connection. The next call reconnects.
                    await self.close()

    async def _swallow_trailing_complete(self, ws: ClientConnection) -> None:
        """Consume the undocumented second `complete` frame if it shows up promptly."""
        try:
            raw = await asyncio.wait_for(ws.recv(), timeout=_TRAILING_COMPLETE_WAIT_S)
        except (TimeoutError, ConnectionClosed):
            return
        try:
            kind = json.loads(raw).get("type") if isinstance(raw, str) else None
        except (json.JSONDecodeError, AttributeError):
            kind = None
        if kind != "complete":
            logger.warning("unexpected timbre frame after completion: type=%s", kind)

    async def synthesize(self, text: str, language: str, voice: str | None = None) -> TimbreAudio:
        """Collect a whole utterance."""
        parts = [chunk async for chunk in self.stream(text, language, voice)]
        stats = self.last_stats
        assert stats is not None
        return TimbreAudio(pcm=b"".join(parts), stats=stats)


def _decode_audio(value: Any) -> bytes:
    if not value:
        return b""
    if not isinstance(value, str):
        raise TimbreProtocolError("Timbre `data.audio` is not a string")
    try:
        return base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise TimbreProtocolError(f"Timbre `data.audio` is not valid base64: {exc}") from exc


def _short(message: str, limit: int = 400) -> str:
    message = " ".join(message.split())
    return message if len(message) <= limit else message[: limit - 1] + "…"

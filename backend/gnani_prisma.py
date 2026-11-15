"""Gnani Prisma streaming speech-to-text client.

Implements the realtime WebSocket API exactly as documented at
https://docs.gnani.ai/api/STT/stt-websocket (read 2026-11-15):

* Endpoint  `wss://api.vachana.ai/stt/v3/stream`
* All configuration is sent as WebSocket upgrade headers ("Connection headers").
* Audio: raw mono signed 16-bit LE PCM, binary frames of exactly 1,024 bytes (512 samples), sent
  at real-time cadence ("Audio format & sending audio").
* Server sends JSON text frames discriminated by `type`: `connected`, `speech_start`,
  `processing`, `transcript`, `error`, `settings_updated` ("Server messages").
* `{"type": "commit"}` closes the open utterance immediately ("Client control frames").
* Prisma v3.0 returns one final `transcript` per utterance (`is_final` is always true) with
  `detected_language_code`. The API has no partial / interim transcripts.
* Missing/invalid API key → handshake refused with HTTP 401. Bad handshake header → `error`
  then close 1008. Session > 15 min → `error` then close 1001.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidHandshake, InvalidStatus, InvalidURI

from backend.audio_processor import FRAME_BYTES, PcmFramer
from backend.config import PRISMA_SAMPLE_RATES, Settings, validate_prisma_language_code

logger = logging.getLogger("voicetrace.prisma")


# --------------------------------------------------------------------------- errors


class PrismaError(Exception):
    """Base class. `retryable` says whether reconnecting can reasonably help."""

    retryable = False


class PrismaAuthError(PrismaError):
    """Handshake refused with HTTP 401/403 — the API key is missing, wrong or not entitled."""

    def __init__(self, status_code: int) -> None:
        super().__init__(
            f"Gnani rejected the API key (HTTP {status_code}). Check GNANI_API_KEY in .env."
        )
        self.status_code = status_code


class PrismaConnectionError(PrismaError):
    """Network failure, timeout or a non-auth HTTP rejection while connecting or sending."""

    def __init__(self, message: str, *, retryable: bool = True, status_code: int | None = None):
        super().__init__(message)
        self.retryable = retryable
        self.status_code = status_code


class PrismaHandshakeError(PrismaError):
    """The socket opened but the server answered with `error` instead of `connected`."""


class PrismaProtocolError(PrismaError):
    """The server sent something the documented protocol does not describe."""


# --------------------------------------------------------------------------- config


@dataclass(frozen=True)
class PrismaConfig:
    api_key: str = field(repr=False)
    url: str = "wss://api.vachana.ai/stt/v3/stream"
    model: str = "prisma-v3.0"
    language_code: str = "indic-auto"
    sample_rate: int = 16_000
    format: str = "verbatim"
    min_silence_ms: int | None = None
    max_speech_s: float | None = None
    idle_timeout_s: int | None = None
    request_id: str | None = None
    connect_timeout_s: float = 10.0

    def __post_init__(self) -> None:
        if not self.api_key:
            raise ValueError("PrismaConfig.api_key is empty")
        if self.sample_rate not in PRISMA_SAMPLE_RATES:
            raise ValueError(f"sample_rate must be one of {PRISMA_SAMPLE_RATES}")
        validate_prisma_language_code(self.language_code)
        if self.max_speech_s is not None and not 5.0 <= self.max_speech_s <= 120.0:
            raise ValueError("max_speech_s must be between 5 and 120 seconds")

    @classmethod
    def from_settings(cls, settings: Settings, **overrides: Any) -> "PrismaConfig":
        values: dict[str, Any] = {
            "api_key": settings.require_gnani_api_key(),
            "url": settings.prisma_ws_url,
            "model": settings.prisma_model,
            "language_code": settings.prisma_language_code,
            "format": settings.prisma_format,
            "min_silence_ms": settings.prisma_min_silence_ms,
            "max_speech_s": settings.prisma_max_speech_s,
            "idle_timeout_s": settings.prisma_idle_timeout_s,
            "connect_timeout_s": settings.prisma_connect_timeout_s,
        }
        values.update(overrides)
        return cls(**values)

    def headers(self) -> dict[str, str]:
        """Upgrade headers, using the current (non-legacy) names from the docs."""
        headers = {
            "x-api-key-id": self.api_key,
            "model": self.model,
            "language_code": self.language_code,
            "x-sample-rate": str(self.sample_rate),
            "format": self.format,
        }
        if self.min_silence_ms is not None:
            headers["x-min-silence-ms"] = str(self.min_silence_ms)
        if self.max_speech_s is not None:
            headers["x-max-speech-s"] = f"{self.max_speech_s:g}"
        if self.idle_timeout_s is not None:
            headers["x-idle-timeout-sec"] = str(self.idle_timeout_s)
        if self.request_id:
            headers["x-api-request-id"] = self.request_id
        return headers


# --------------------------------------------------------------------------- events


@dataclass(frozen=True)
class PrismaEvent:
    """`received_at` is `time.monotonic()` when the frame arrived (for latency maths)."""

    received_at: float
    raw: dict[str, Any] = field(repr=False)


@dataclass(frozen=True)
class PrismaConnected(PrismaEvent):
    request_id: str | None
    sample_rate: int | None
    chunk_size: int | None
    language_code: str | None
    format: str | None
    message: str | None


@dataclass(frozen=True)
class PrismaSpeechStart(PrismaEvent):
    utterance_id: str | None


@dataclass(frozen=True)
class PrismaProcessing(PrismaEvent):
    pass


@dataclass(frozen=True)
class PrismaTranscript(PrismaEvent):
    text: str
    detected_language_code: str | None
    segment_id: str | None
    segment_index: int | None
    utterance_id: str | None
    audio_duration_ms: float | None
    server_latency_ms: float | None
    is_final: bool


@dataclass(frozen=True)
class PrismaServerError(PrismaEvent):
    message: str


@dataclass(frozen=True)
class PrismaOther(PrismaEvent):
    """A frame type we do not act on (e.g. `settings_updated`)."""

    type: str


@dataclass(frozen=True)
class PrismaClosed(PrismaEvent):
    """Always the last event from `events()`. `raw` is empty."""

    code: int | None
    reason: str


def _num(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def parse_server_message(raw_text: str | bytes, received_at: float) -> PrismaEvent:
    """Turn one server frame into a typed event. Raises PrismaProtocolError on garbage."""
    if isinstance(raw_text, bytes):
        raise PrismaProtocolError("unexpected binary frame from Prisma")
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise PrismaProtocolError(f"non-JSON frame from Prisma: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("type"), str):
        raise PrismaProtocolError("Prisma frame has no string `type` field")

    kind = data["type"]
    if kind == "transcript":
        index = data.get("segment_index")
        return PrismaTranscript(
            received_at=received_at,
            raw=data,
            text=str(data.get("text") or ""),
            detected_language_code=data.get("detected_language_code") or None,
            segment_id=data.get("segment_id") or None,
            segment_index=index if isinstance(index, int) else None,
            utterance_id=data.get("utterance_id") or None,
            audio_duration_ms=_num(data.get("audio_duration_ms")),
            server_latency_ms=_num(data.get("latency")),
            is_final=bool(data.get("is_final", True)),
        )
    if kind == "connected":
        config = data.get("config") if isinstance(data.get("config"), dict) else {}
        return PrismaConnected(
            received_at=received_at,
            raw=data,
            request_id=data.get("request_id"),
            sample_rate=config.get("sample_rate"),
            chunk_size=config.get("chunk_size"),
            language_code=config.get("language_code"),
            format=config.get("format"),
            message=data.get("message"),
        )
    if kind == "speech_start":
        return PrismaSpeechStart(received_at=received_at, raw=data, utterance_id=data.get("utterance_id"))
    if kind == "processing":
        return PrismaProcessing(received_at=received_at, raw=data)
    if kind == "error":
        return PrismaServerError(
            received_at=received_at, raw=data, message=str(data.get("message") or "unknown error")
        )
    return PrismaOther(received_at=received_at, raw=data, type=kind)


# --------------------------------------------------------------------------- client


class PrismaStreamClient:
    """One Prisma streaming session.

        async with PrismaStreamClient(config) as client:   # connects, waits for `connected`
            await client.send_audio(pcm_bytes)              # any size; re-framed to 1,024 bytes
            await client.commit()
            async for event in client.events(): ...

    The caller is responsible for pacing `send_audio` at real time (live capture does this
    naturally). A session lasts at most 15 minutes server-side; `events()` ends with a
    `PrismaClosed` event and the owner should open a new client to continue.
    """

    def __init__(self, config: PrismaConfig) -> None:
        self._config = config
        self._ws: ClientConnection | None = None
        self._framer = PcmFramer(FRAME_BYTES)
        self._seen_segments: set[str] = set()
        self.connected: PrismaConnected | None = None
        self.frames_sent = 0
        self.duplicates_dropped = 0
        self.connect_duration_s: float | None = None

    # -- lifecycle

    async def __aenter__(self) -> "PrismaStreamClient":
        await self.connect()
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.close()

    @property
    def is_open(self) -> bool:
        return self._ws is not None and self._ws.close_code is None

    async def connect(self) -> PrismaConnected:
        """Open the socket and wait for the server's `connected` frame."""
        if self._ws is not None:
            raise PrismaError("client already connected; create a new PrismaStreamClient")
        cfg = self._config
        started = time.monotonic()
        try:
            ws = await connect(
                cfg.url,
                additional_headers=cfg.headers(),
                open_timeout=cfg.connect_timeout_s,
                max_size=1 << 20,
            )
        except InvalidStatus as exc:
            status = exc.response.status_code
            if status in (401, 403):
                raise PrismaAuthError(status) from exc
            raise PrismaConnectionError(
                f"Prisma refused the WebSocket handshake with HTTP {status}",
                retryable=status == 429 or status >= 500,
                status_code=status,
            ) from exc
        except InvalidURI as exc:
            raise PrismaConnectionError(f"invalid PRISMA_WS_URL: {exc}", retryable=False) from exc
        except (TimeoutError, OSError, InvalidHandshake) as exc:
            raise PrismaConnectionError(
                f"could not connect to Prisma: {type(exc).__name__}: {exc}"
            ) from exc

        try:
            first = await asyncio.wait_for(ws.recv(), timeout=cfg.connect_timeout_s)
            event = parse_server_message(first, time.monotonic())
        except TimeoutError as exc:
            await ws.close()
            raise PrismaConnectionError("Prisma did not send `connected` in time") from exc
        except ConnectionClosed as exc:
            raise PrismaHandshakeError(
                f"Prisma closed the connection during setup (code {exc.rcvd.code if exc.rcvd else None}"
                f", reason {exc.rcvd.reason if exc.rcvd else ''!r})"
            ) from exc
        except PrismaProtocolError:
            await ws.close()
            raise

        if isinstance(event, PrismaServerError):
            await ws.close()
            raise PrismaHandshakeError(f"Prisma rejected the session: {event.message}")
        if not isinstance(event, PrismaConnected):
            await ws.close()
            raise PrismaProtocolError(f"expected `connected`, got `{event.raw.get('type')}`")

        self._ws = ws
        self.connected = event
        self.connect_duration_s = event.received_at - started
        logger.info(
            "prisma connected request_id=%s model=%s language_code=%s connect_ms=%.0f",
            event.request_id, cfg.model, cfg.language_code, self.connect_duration_s * 1000,
        )
        return event

    async def close(self) -> None:
        if self._ws is not None and self._ws.close_code is None:
            await self._ws.close()

    # -- sending

    def _require_ws(self) -> ClientConnection:
        if self._ws is None:
            raise PrismaError("not connected; call connect() first")
        return self._ws

    async def _send(self, payload: bytes | str) -> None:
        ws = self._require_ws()
        try:
            await ws.send(payload)
        except ConnectionClosed as exc:
            raise PrismaConnectionError(
                f"Prisma connection closed while sending (code {ws.close_code}, "
                f"reason {ws.close_reason!r})"
            ) from exc

    async def send_audio(self, pcm: bytes) -> int:
        """Queue PCM (16-bit LE mono) and send every complete 1,024-byte frame. Returns frames sent."""
        sent = 0
        for frame in self._framer.push(pcm):
            await self._send(frame)
            sent += 1
        self.frames_sent += sent
        return sent

    async def flush(self) -> None:
        """Send any buffered partial frame, zero-padded to 1,024 bytes."""
        frame = self._framer.flush()
        if frame is not None:
            await self._send(frame)
            self.frames_sent += 1

    async def commit(self) -> None:
        """Ask the server to close the open utterance now instead of waiting for silence."""
        await self.flush()
        await self._send(json.dumps({"type": "commit"}))

    # -- receiving

    async def events(self) -> AsyncIterator[PrismaEvent]:
        """Yield server events until the connection ends; the last event is `PrismaClosed`.

        Transcripts whose `segment_id` was already seen are dropped (dedup).
        """
        ws = self._require_ws()
        try:
            async for raw in ws:
                try:
                    event = parse_server_message(raw, time.monotonic())
                except PrismaProtocolError as exc:
                    logger.warning("prisma sent an unparseable frame: %s", exc)
                    continue
                if isinstance(event, PrismaTranscript) and event.segment_id:
                    if event.segment_id in self._seen_segments:
                        self.duplicates_dropped += 1
                        logger.debug("dropping duplicate segment %s", event.segment_id)
                        continue
                    self._seen_segments.add(event.segment_id)
                if isinstance(event, PrismaServerError):
                    logger.warning("prisma error frame: %s", event.message)
                yield event
        except ConnectionClosed:
            pass
        logger.info("prisma closed code=%s reason=%r", ws.close_code, ws.close_reason)
        yield PrismaClosed(
            received_at=time.monotonic(), raw={}, code=ws.close_code, reason=ws.close_reason or ""
        )


async def connect_with_retry(
    config: PrismaConfig,
    *,
    max_attempts: int = 3,
    base_delay_s: float = 0.5,
    max_delay_s: float = 8.0,
) -> PrismaStreamClient:
    """Connect, retrying only retryable failures with bounded exponential backoff + jitter.

    Auth and handshake-configuration errors are raised immediately — retrying cannot fix them.
    """
    attempt = 0
    while True:
        attempt += 1
        client = PrismaStreamClient(config)
        try:
            await client.connect()
            return client
        except PrismaError as exc:
            if not exc.retryable or attempt >= max_attempts:
                raise
            delay = min(max_delay_s, base_delay_s * 2 ** (attempt - 1)) * random.uniform(0.5, 1.0)
            logger.warning(
                "prisma connect attempt %d/%d failed (%s); retrying in %.1fs",
                attempt, max_attempts, exc, delay,
            )
            await asyncio.sleep(delay)

"""Wire protocol between the Chrome extension and this backend (`/ws`). This file is authoritative.

Transport: one WebSocket per capture session.

Client → server
    text frames   JSON control messages: `hello` (must be first), `config_update`, `ping`, `stop`
    binary frames call audio: mono signed 16-bit little-endian PCM at 16,000 Hz, any chunking,
                  at most MAX_AUDIO_FRAME_BYTES per frame

Server → client
    text frames   JSON: `ready`, `speech_state`, `transcript_final`, `translation`,
                  `audio_start`, `audio_chunk`, `audio_end`, `metrics`, `status`, `error`, `pong`
    binary frames translated speech. Every binary frame is announced by the `audio_chunk` text
                  frame sent immediately before it (WebSocket preserves order), which carries the
                  `message_id`, the chunk `seq` and the exact `byte_length`.

One utterance = one `message_id`, shared by its `transcript_final`, `translation` and audio
frames. Audio for one message is never interleaved with audio for another.

Close codes used by the server: 1000 normal (`stop`), 4400 protocol violation, 4401 bad or
missing token, 4408 no `hello` in time, 4429 too many sessions, 1011 internal error.
A disallowed `Origin` is refused before the WebSocket opens (HTTP 403).
"""
from __future__ import annotations

from typing import Annotated, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, field_validator

from backend.config import PRISMA_LANGUAGES

PROTOCOL_VERSION = 1

# Inbound call audio
AUDIO_IN_SAMPLE_RATE = 16_000
AUDIO_IN_FORMAT = "pcm_s16le"
MAX_AUDIO_FRAME_BYTES = 64_000  # 2 s of 16 kHz mono 16-bit audio; real frames are ~1-3 KB
MAX_TEXT_FRAME_CHARS = 4_096

# Outbound translated speech
AUDIO_OUT_FORMAT = "pcm_s16le"

# Languages the user can pick as the translation target.
TARGET_LANGUAGES: tuple[str, ...] = tuple(sorted(PRISMA_LANGUAGES))

CLOSE_NORMAL = 1000
CLOSE_INTERNAL_ERROR = 1011
CLOSE_PROTOCOL_ERROR = 4400
CLOSE_UNAUTHORIZED = 4401
CLOSE_HELLO_TIMEOUT = 4408
CLOSE_TOO_MANY_SESSIONS = 4429


class ProtocolError(ValueError):
    """An inbound frame does not follow the protocol. `code` goes into the `error` message."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class _Message(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)


def _check_target_lang(value: str) -> str:
    if value not in TARGET_LANGUAGES:
        raise ValueError(f"unsupported target_lang {value!r}; supported: {list(TARGET_LANGUAGES)}")
    return value


# --------------------------------------------------------------------------- client → server


class Hello(_Message):
    type: Literal["hello"] = "hello"
    token: str = Field(min_length=1, max_length=256, repr=False)
    target_lang: str
    client_version: str = Field(default="unknown", max_length=64)
    protocol_version: int = PROTOCOL_VERSION
    sample_rate: int = AUDIO_IN_SAMPLE_RATE

    _lang = field_validator("target_lang")(_check_target_lang)

    @field_validator("sample_rate")
    @classmethod
    def _only_16k(cls, value: int) -> int:
        if value != AUDIO_IN_SAMPLE_RATE:
            raise ValueError(f"sample_rate must be {AUDIO_IN_SAMPLE_RATE}; resample in the client")
        return value

    @field_validator("protocol_version")
    @classmethod
    def _known_version(cls, value: int) -> int:
        if value != PROTOCOL_VERSION:
            raise ValueError(f"protocol_version {value} is not supported (server speaks {PROTOCOL_VERSION})")
        return value


class ConfigUpdate(_Message):
    type: Literal["config_update"] = "config_update"
    target_lang: str

    _lang = field_validator("target_lang")(_check_target_lang)


class Ping(_Message):
    type: Literal["ping"] = "ping"
    t: float | None = None  # client timestamp, echoed back so the client can measure round trip


class Stop(_Message):
    type: Literal["stop"] = "stop"


ClientMessage = Annotated[Union[Hello, ConfigUpdate, Ping, Stop], Field(discriminator="type")]
_client_adapter: TypeAdapter[ClientMessage] = TypeAdapter(ClientMessage)


def parse_client_message(raw: str) -> Hello | ConfigUpdate | Ping | Stop:
    """Validate one inbound text frame. Raises ProtocolError with a client-safe message."""
    if len(raw) > MAX_TEXT_FRAME_CHARS:
        raise ProtocolError("message_too_large", f"text frame exceeds {MAX_TEXT_FRAME_CHARS} characters")
    try:
        return _client_adapter.validate_json(raw)
    except ValidationError as exc:
        first = exc.errors(include_url=False, include_input=False)[0]
        where = ".".join(str(part) for part in first["loc"] if part not in ("hello", "config_update", "ping", "stop"))
        detail = first["msg"].removeprefix("Value error, ")
        raise ProtocolError("invalid_message", f"{where}: {detail}" if where else detail) from exc


def validate_audio_frame(frame: bytes) -> None:
    if len(frame) == 0:
        raise ProtocolError("invalid_audio", "empty audio frame")
    if len(frame) > MAX_AUDIO_FRAME_BYTES:
        raise ProtocolError("audio_frame_too_large", f"audio frame exceeds {MAX_AUDIO_FRAME_BYTES} bytes")
    if len(frame) % 2:
        raise ProtocolError("invalid_audio", "audio frame has an odd byte count (expected 16-bit samples)")


# --------------------------------------------------------------------------- server → client


class Providers(_Message):
    stt: str
    translation: str
    tts: str
    mock: bool  # True if ANY stage is a mock; the UI must show a MOCK badge


class Ready(_Message):
    type: Literal["ready"] = "ready"
    session_id: str
    protocol_version: int = PROTOCOL_VERSION
    target_lang: str
    audio_in_sample_rate: int = AUDIO_IN_SAMPLE_RATE
    audio_in_format: str = AUDIO_IN_FORMAT
    max_audio_frame_bytes: int = MAX_AUDIO_FRAME_BYTES
    providers: Providers
    server_version: str


class SpeechState(_Message):
    """Prisma has no partial transcripts; this drives a "listening / transcribing" indicator."""

    type: Literal["speech_state"] = "speech_state"
    session_id: str
    state: Literal["idle", "speech", "transcribing"]


class TranscriptFinal(_Message):
    type: Literal["transcript_final"] = "transcript_final"
    session_id: str
    message_id: str
    text: str
    detected_lang: str | None = None
    audio_duration_ms: float | None = None


class Translation(_Message):
    type: Literal["translation"] = "translation"
    session_id: str
    message_id: str
    text: str
    source_lang: str | None = None
    target_lang: str
    provider: str
    is_mock: bool = False
    passthrough: bool = False
    warnings: tuple[str, ...] = ()
    latency_ms: float | None = None


class AudioStart(_Message):
    type: Literal["audio_start"] = "audio_start"
    session_id: str
    message_id: str
    sample_rate: int
    channels: Literal[1] = 1
    format: Literal["pcm_s16le"] = AUDIO_OUT_FORMAT
    voice: str | None = None
    is_mock: bool = False


class AudioChunk(_Message):
    """Announces the binary frame that follows immediately."""

    type: Literal["audio_chunk"] = "audio_chunk"
    session_id: str
    message_id: str
    seq: int = Field(ge=0)
    byte_length: int = Field(gt=0)


class AudioEnd(_Message):
    type: Literal["audio_end"] = "audio_end"
    session_id: str
    message_id: str
    chunks: int
    total_bytes: int
    duration_ms: float
    aborted: bool = False  # True if synthesis failed part-way; the client should drop the rest


class Metrics(_Message):
    """Server-side timings for one utterance, sent after its last frame. All times are measured
    from the moment the final transcript arrived from speech recognition."""

    type: Literal["metrics"] = "metrics"
    session_id: str
    message_id: str
    spoken: bool  # False: subtitle only (same language, or speech synthesis failed)
    stt_latency_ms: float | None = None  # as reported by the STT service for the segment
    translation_latency_ms: float | None = None
    transcript_to_translation_ms: float | None = None
    tts_first_chunk_ms: float | None = None  # TTS request sent → first audio bytes
    transcript_to_first_audio_ms: float | None = None
    transcript_to_audio_end_ms: float | None = None
    speech_duration_ms: float | None = None


class Status(_Message):
    type: Literal["status"] = "status"
    session_id: str | None = None
    code: str
    message: str


class Error(_Message):
    type: Literal["error"] = "error"
    session_id: str | None = None
    message_id: str | None = None
    code: str
    message: str
    retryable: bool = False


class Pong(_Message):
    type: Literal["pong"] = "pong"
    t: float | None = None


ServerMessage = Union[
    Ready, SpeechState, TranscriptFinal, Translation, AudioStart, AudioChunk, AudioEnd, Metrics,
    Status, Error, Pong,
]

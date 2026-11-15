"""Outbound side of a session: typed JSON messages and translated-speech audio to the client.

`ClientChannel` is the only thing a pipeline uses to talk to the extension. It guarantees:
* frames are written one at a time (a single send lock), so an `audio_chunk` announcement is
  always immediately followed by its binary frame;
* audio for one `message_id` is never interleaved with audio for another (`send_utterance_audio`
  holds a per-session audio lock for the whole utterance);
* a closed socket turns into `ChannelClosed` instead of a transport-specific exception.
"""
from __future__ import annotations

import asyncio
import logging
from typing import AsyncIterator, Protocol

from backend import protocol as p
from backend.session_manager import Session

logger = logging.getLogger("voicetrace.transport")

# 100 ms of 24 kHz mono 16-bit audio. Small enough to start playback quickly, large enough to
# keep per-frame overhead negligible.
DEFAULT_CHUNK_MS = 100


class ChannelClosed(Exception):
    """The client went away; stop producing output for this session."""


class Transport(Protocol):
    """What a channel needs from the socket (satisfied by starlette's WebSocket)."""

    async def send_text(self, data: str) -> None: ...
    async def send_bytes(self, data: bytes) -> None: ...


class ClientChannel:
    def __init__(self, transport: Transport, session: Session) -> None:
        self._transport = transport
        self._session = session
        self._send_lock = asyncio.Lock()
        self._audio_lock = asyncio.Lock()
        self._closed = False

    @property
    def session(self) -> Session:
        return self._session

    @property
    def closed(self) -> bool:
        return self._closed

    def mark_closed(self) -> None:
        self._closed = True

    async def _write(self, text: str, payload: bytes | None = None) -> None:
        if self._closed:
            raise ChannelClosed()
        async with self._send_lock:
            try:
                await self._transport.send_text(text)
                if payload is not None:
                    await self._transport.send_bytes(payload)
            except Exception as exc:  # starlette/uvicorn raise several types once the peer is gone
                self._closed = True
                raise ChannelClosed() from exc

    async def send(self, message: p.ServerMessage) -> None:
        await self._write(message.model_dump_json(exclude_none=True))

    async def send_error(
        self, code: str, message: str, *, retryable: bool = False, message_id: str | None = None
    ) -> None:
        await self.send(p.Error(
            session_id=self._session.session_id, message_id=message_id,
            code=code, message=message, retryable=retryable,
        ))

    async def send_status(self, code: str, message: str) -> None:
        await self.send(p.Status(session_id=self._session.session_id, code=code, message=message))

    async def send_utterance_audio(
        self,
        message_id: str,
        pcm_chunks: AsyncIterator[bytes],
        sample_rate: int,
        *,
        voice: str | None = None,
        is_mock: bool = False,
        chunk_ms: int = DEFAULT_CHUNK_MS,
    ) -> p.AudioEnd:
        """Forward one utterance of mono 16-bit PCM as `audio_start`, chunk pairs, `audio_end`.

        Incoming chunks of any size are re-cut into `chunk_ms` pieces as they arrive (nothing is
        held back until the end). If the source raises part-way, `audio_end` is still sent with
        `aborted=True` so the client can discard the partial utterance, then the error is
        re-raised for the caller to report.
        """
        session_id = self._session.session_id
        chunk_bytes = max(2, int(sample_rate * chunk_ms / 1000) * 2)
        async with self._audio_lock:
            await self.send(p.AudioStart(
                session_id=session_id, message_id=message_id, sample_rate=sample_rate,
                voice=voice, is_mock=is_mock,
            ))
            seq = 0
            total = 0
            buffer = bytearray()
            failure: BaseException | None = None

            async def emit(piece: bytes) -> None:
                nonlocal seq, total
                announce = p.AudioChunk(
                    session_id=session_id, message_id=message_id, seq=seq, byte_length=len(piece)
                )
                await self._write(announce.model_dump_json(), piece)
                seq += 1
                total += len(piece)

            try:
                async for chunk in pcm_chunks:
                    buffer.extend(chunk)
                    while len(buffer) >= chunk_bytes:
                        piece = bytes(buffer[:chunk_bytes])
                        del buffer[:chunk_bytes]
                        await emit(piece)
                if buffer:
                    tail = bytes(buffer[: len(buffer) - (len(buffer) % 2)])
                    if tail:
                        await emit(tail)
            except ChannelClosed:
                raise
            except Exception as exc:  # synthesis failed part-way
                failure = exc

            end = p.AudioEnd(
                session_id=session_id, message_id=message_id, chunks=seq, total_bytes=total,
                duration_ms=round(total / 2 / sample_rate * 1000, 1), aborted=failure is not None,
            )
            await self.send(end)
            self._session.audio_bytes_out += total
            if failure is not None:
                raise failure
            return end

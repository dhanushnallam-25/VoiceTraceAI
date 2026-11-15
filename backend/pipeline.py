"""What sits behind a session's WebSocket: call audio in, subtitles + translated speech out.

`SessionPipeline` is the seam between the transport (websocket_manager.py) and the AI stages.
The transport calls `start` once, `feed_audio` for every validated audio frame, and `stop` when
the client leaves. A pipeline talks back only through the `ClientChannel` it was given.

`SpeechPipeline` is the real one:

    call audio ──► Prisma STT ──► final transcript ──► translation ──► Timbre TTS ──► client
                   (streaming)     `transcript_final`   `translation`   `audio_*` frames

* One Prisma connection per session, re-opened automatically when Gnani closes it (15-minute
  session cap, idle timeout, network drop). Audio that arrives while it is down is dropped.
* Long monologues: we ask Prisma to cut speech every `x-max-speech-s` seconds. Live testing
  showed that cap is not always applied (2 of 5 runs returned 20 s of speech as one transcript),
  so a watchdog also sends the documented `{"type": "commit"}` frame when an utterance has been
  open longer than the cap plus a grace period.
* Every final transcript gets a `message_id`. Its translation starts immediately (several can be
  in flight), but results are delivered strictly in utterance order, and speech for one
  utterance is fully sent before the next begins.
* A failure in one utterance is reported with an `error` message for that `message_id`; the
  session carries on.
* If the speaker already uses the listener's language the text is passed through as a subtitle
  and, by default, not spoken again.

`TransportOnlyPipeline` is the fallback when credentials are missing: it accepts audio and says
plainly that nothing is processed. It is not a mock of the AI stages.
"""
from __future__ import annotations

import asyncio
import logging
import time
from abc import ABC, abstractmethod
from collections import deque
from dataclasses import dataclass
from typing import AsyncIterator, Awaitable, Callable

from backend import protocol as p
from backend.audio_stream import ChannelClosed, ClientChannel
from backend.config import Settings
from backend.gnani_prisma import (
    PrismaClosed,
    PrismaConfig,
    PrismaError,
    PrismaServerError,
    PrismaSpeechStart,
    PrismaStreamClient,
    PrismaTranscript,
    connect_with_retry,
)
from backend.gnani_timbre import TimbreClient, TimbreConfig, TimbreError
from backend.session_manager import Session
from backend.translation_provider import (
    TranslationError,
    TranslationProvider,
    TranslationResult,
    create_translation_provider,
)

logger = logging.getLogger("voicetrace.pipeline")


class SessionPipeline(ABC):
    """One instance per session. Methods are called from the session's receive loop, in order."""

    #: Reported to the client in `ready` so the UI can show what is real and what is mocked.
    providers: p.Providers

    @abstractmethod
    async def start(self, channel: ClientChannel) -> None:
        """Called once after `ready` has been sent. Open upstream connections here."""

    @abstractmethod
    async def feed_audio(self, pcm: bytes) -> None:
        """One frame of 16 kHz mono 16-bit PCM from the call. Must not block for long."""

    @abstractmethod
    async def set_target_lang(self, target_lang: str) -> None:
        """The user picked a different language; applies to utterances from now on."""

    @abstractmethod
    async def stop(self) -> None:
        """The session is over. Cancel work and close upstream connections. Must not raise."""


PipelineFactory = Callable[[Session], SessionPipeline]


class TransportOnlyPipeline(SessionPipeline):
    providers = p.Providers(stt="none", translation="none", tts="none", mock=False)

    def __init__(self, session: Session) -> None:
        self._session = session

    async def start(self, channel: ClientChannel) -> None:
        await channel.send_status(
            "transport_only",
            "Connected, but audio is not being processed: the speech pipeline is not running "
            "(credentials are missing on the backend), so no subtitles or translated audio will arrive.",
        )

    async def feed_audio(self, pcm: bytes) -> None:
        return None  # counted by the transport; nothing else to do

    async def set_target_lang(self, target_lang: str) -> None:
        return None

    async def stop(self) -> None:
        return None


# --------------------------------------------------------------------------- real pipeline


@dataclass
class _Utterance:
    message_id: str
    source_lang: str | None
    target_lang: str
    received_at: float  # monotonic time the final transcript arrived from Prisma
    stt_latency_ms: float | None
    translation: "asyncio.Task[TranslationResult]"


SttConnect = Callable[[PrismaConfig], Awaitable[PrismaStreamClient]]

MAX_STT_CONNECT_FAILURES = 5
CONTEXT_UTTERANCES = 3
FORCE_COMMIT_GRACE_S = 1.5  # how long past x-max-speech-s we wait for Prisma to cut by itself


class SpeechPipeline(SessionPipeline):
    def __init__(
        self,
        session: Session,
        *,
        prisma_config: PrismaConfig,
        timbre_config: TimbreConfig,
        translator: TranslationProvider,
        speak_passthrough: bool = False,
        stt_connect: SttConnect = connect_with_retry,
        reconnect_delay_s: float = 1.0,
        force_commit_after_s: float | None = None,
    ) -> None:
        self._session = session
        self._prisma_config = prisma_config
        self._timbre_config = timbre_config
        self._translator = translator
        self._speak_passthrough = speak_passthrough
        self._stt_connect = stt_connect
        self._reconnect_delay_s = reconnect_delay_s
        if force_commit_after_s is None and prisma_config.max_speech_s is not None:
            force_commit_after_s = prisma_config.max_speech_s + FORCE_COMMIT_GRACE_S
        self._force_commit_after_s = force_commit_after_s
        self._open_speech: dict[str, float] = {}  # utterance id → when its speech_start arrived
        self.forced_commits = 0
        self.providers = p.Providers(
            stt=prisma_config.model,
            translation=f"{translator.name}:{translator.model}" if translator.model else translator.name,
            tts=timbre_config.model,
            mock=translator.is_mock,
        )

        self._channel: ClientChannel | None = None
        self._target_lang = session.target_lang
        self._prisma: PrismaStreamClient | None = None
        self._tts = TimbreClient(timbre_config)
        self._queue: asyncio.Queue[_Utterance] = asyncio.Queue()
        self._context: deque[str] = deque(maxlen=CONTEXT_UTTERANCES)
        self._stt_task: asyncio.Task[None] | None = None
        self._out_task: asyncio.Task[None] | None = None
        self._watchdog_task: asyncio.Task[None] | None = None
        self._stopping = False
        self._stt_fatal = False
        self.dropped_audio_bytes = 0
        self.stt_connections = 0

    # -- SessionPipeline

    async def start(self, channel: ClientChannel) -> None:
        self._channel = channel
        # Connect before returning: the transport does not read audio frames until start() is
        # done, so nothing the client sends right after `ready` is lost.
        first = await self._connect_stt(initial=True)
        self._prisma = first  # usable immediately; the loop below takes it over
        self._stt_task = asyncio.create_task(self._stt_loop(first), name=f"stt-{self._session.session_id[:8]}")
        self._out_task = asyncio.create_task(self._output_loop(), name=f"out-{self._session.session_id[:8]}")
        if self._force_commit_after_s is not None:
            self._watchdog_task = asyncio.create_task(
                self._long_speech_watchdog(), name=f"watchdog-{self._session.session_id[:8]}"
            )
        if first is not None:
            await channel.send_status("pipeline_ready", "Listening. Subtitles and translated speech will follow.")

    async def feed_audio(self, pcm: bytes) -> None:
        client = self._prisma
        if client is None or not client.is_open:
            self.dropped_audio_bytes += len(pcm)
            return
        try:
            await client.send_audio(pcm)
        except PrismaError:
            self.dropped_audio_bytes += len(pcm)  # the STT loop notices the close and reconnects

    async def set_target_lang(self, target_lang: str) -> None:
        self._target_lang = target_lang

    async def stop(self) -> None:
        self._stopping = True
        tasks = [t for t in (self._stt_task, self._out_task, self._watchdog_task) if t is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        while not self._queue.empty():
            self._queue.get_nowait().translation.cancel()
        for closer in (self._prisma.close() if self._prisma else None, self._tts.close()):
            if closer is not None:
                try:
                    await closer
                except Exception:
                    logger.debug("error while closing an upstream connection", exc_info=True)
        if self.dropped_audio_bytes:
            logger.info(
                "session %s dropped %.1fs of audio while STT was reconnecting",
                self._session.session_id, self.dropped_audio_bytes / 32_000,
            )

    # -- speech-to-text side

    async def _connect_stt(self, *, initial: bool) -> PrismaStreamClient | None:
        """One connection attempt (with the client's own bounded retries). Reports failures."""
        assert self._channel is not None
        try:
            client = await self._stt_connect(self._prisma_config)
        except PrismaError as exc:
            logger.warning("session %s STT connect failed: %s", self._session.session_id, exc)
            if not exc.retryable:
                self._stt_fatal = True  # bad key / rejected configuration: retrying cannot help
            await self._channel.send_error(
                "stt_unavailable" if exc.retryable else "stt_rejected",
                f"speech recognition is not available: {exc}",
                retryable=exc.retryable,
            )
            return None
        self.stt_connections += 1
        if not initial:
            await self._channel.send_status("stt_reconnected", "Speech recognition reconnected.")
        return client

    async def _stt_loop(self, client: PrismaStreamClient | None) -> None:
        assert self._channel is not None
        channel = self._channel
        failures = 0 if client is not None else 1
        try:
            while not self._stopping:
                if client is None:
                    if self._stt_fatal:
                        return
                    if failures >= MAX_STT_CONNECT_FAILURES:
                        await channel.send_error(
                            "stt_gave_up", "speech recognition could not be reached; restart translation",
                        )
                        return
                    await asyncio.sleep(min(self._reconnect_delay_s * 2 ** (failures - 1), 10.0))
                    client = await self._connect_stt(initial=False)
                    if client is None:
                        failures += 1
                        continue
                failures = 0
                self._prisma = client
                opened = time.monotonic()
                try:
                    async for event in client.events():
                        await self._on_stt_event(event)
                finally:
                    self._prisma = None
                    self._open_speech.clear()
                    await client.close()
                client = None
                if self._stopping:
                    return
                # Gnani closed the stream (15-minute cap, idle timeout, network). Reconnect.
                if time.monotonic() - opened < 5.0:
                    failures += 1  # closing straight away counts towards giving up
                await channel.send(p.SpeechState(session_id=self._session.session_id, state="idle"))
                await channel.send_status("stt_reconnecting", "Speech recognition disconnected; reconnecting.")
        except ChannelClosed:
            return

    async def _on_stt_event(self, event: object) -> None:
        assert self._channel is not None
        channel, session_id = self._channel, self._session.session_id
        if isinstance(event, PrismaSpeechStart):
            self._open_speech[event.utterance_id or f"anon-{len(self._open_speech)}"] = event.received_at
            await channel.send(p.SpeechState(session_id=session_id, state="speech"))
        elif isinstance(event, PrismaTranscript):
            # After a forced cut Prisma announces the next utterance *before* it delivers this
            # transcript, so only report "idle" when nothing else is open.
            if event.utterance_id in self._open_speech:
                del self._open_speech[event.utterance_id]
            elif self._open_speech:
                del self._open_speech[next(iter(self._open_speech))]
            await channel.send(p.SpeechState(
                session_id=session_id, state="speech" if self._open_speech else "idle"
            ))
            text = event.text.strip()
            if not text:
                return
            message_id = self._session.next_message_id()
            await channel.send(p.TranscriptFinal(
                session_id=session_id, message_id=message_id, text=text,
                detected_lang=event.detected_language_code, audio_duration_ms=event.audio_duration_ms,
            ))
            target = self._target_lang
            translation = asyncio.create_task(
                self._translator.translate(
                    text, event.detected_language_code, target, context=tuple(self._context)
                )
            )
            self._context.append(text)
            await self._queue.put(_Utterance(
                message_id=message_id, source_lang=event.detected_language_code, target_lang=target,
                received_at=event.received_at, stt_latency_ms=event.server_latency_ms, translation=translation,
            ))
        elif isinstance(event, PrismaServerError):
            await channel.send_error("stt_error", f"speech recognition error: {event.message}", retryable=True)
        elif isinstance(event, PrismaClosed):
            logger.info("session %s STT stream closed code=%s", session_id, event.code)

    async def _long_speech_watchdog(self) -> None:
        """Force a transcript when an utterance stays open past the cap (see module docstring)."""
        limit = self._force_commit_after_s
        assert limit is not None
        while True:
            await asyncio.sleep(min(0.25, limit / 4))
            client = self._prisma
            if client is None or not self._open_speech:
                continue
            utterance_id, opened = next(iter(self._open_speech.items()))
            now = time.monotonic()
            if now - opened < limit:
                continue
            try:
                await client.commit()
            except PrismaError:
                continue  # the STT loop is already handling the disconnect
            self.forced_commits += 1
            self._open_speech[utterance_id] = now  # do not commit again until another full period
            logger.info(
                "session %s forced a transcript after %.1fs of continuous speech",
                self._session.session_id, now - opened,
            )

    # -- translation + speech side (strictly in utterance order)

    async def _output_loop(self) -> None:
        assert self._channel is not None
        while True:
            utterance = await self._queue.get()
            try:
                await self._deliver(utterance)
            except ChannelClosed:
                return
            except asyncio.CancelledError:
                utterance.translation.cancel()
                raise
            except Exception:
                logger.exception("utterance %s failed unexpectedly", utterance.message_id)
                try:
                    await self._channel.send_error(
                        "pipeline_error", "this utterance could not be processed",
                        retryable=True, message_id=utterance.message_id,
                    )
                except ChannelClosed:
                    return

    async def _deliver(self, u: _Utterance) -> None:
        assert self._channel is not None
        channel, session_id = self._channel, self._session.session_id
        try:
            result = await u.translation
        except (TranslationError, ValueError) as exc:
            logger.warning("utterance %s translation failed: %s", u.message_id, type(exc).__name__)
            await channel.send_error(
                "translation_failed", f"translation failed: {_public(exc)}",
                retryable=getattr(exc, "retryable", False), message_id=u.message_id,
            )
            return
        translated_at = time.monotonic()
        await channel.send(p.Translation(
            session_id=session_id, message_id=u.message_id, text=result.text,
            source_lang=u.source_lang, target_lang=u.target_lang, provider=result.provider,
            is_mock=result.is_mock, passthrough=result.passthrough, warnings=result.warnings,
            latency_ms=round(result.latency_ms, 1),
        ))

        metrics = dict(
            session_id=session_id, message_id=u.message_id, stt_latency_ms=u.stt_latency_ms,
            translation_latency_ms=round(result.latency_ms, 1),
            transcript_to_translation_ms=_ms(u.received_at, translated_at),
        )
        if result.passthrough and not self._speak_passthrough:
            await channel.send(p.Metrics(**metrics, spoken=False))
            return

        tts_started = time.monotonic()
        first_chunk_at: float | None = None

        async def speech() -> AsyncIterator[bytes]:
            nonlocal first_chunk_at
            async for chunk in self._tts.stream(result.text, u.target_lang):
                if first_chunk_at is None:
                    first_chunk_at = time.monotonic()
                yield chunk

        try:
            voice = self._timbre_config.voice_for(u.target_lang)
            end = await channel.send_utterance_audio(
                u.message_id, speech(), self._timbre_config.sample_rate, voice=voice, is_mock=False
            )
        except (TimbreError, ValueError) as exc:
            logger.warning("utterance %s TTS failed: %s", u.message_id, type(exc).__name__)
            await channel.send_error(
                "tts_failed", f"speech synthesis failed: {_public(exc)}",
                retryable=getattr(exc, "retryable", False), message_id=u.message_id,
            )
            await channel.send(p.Metrics(**metrics, spoken=False))
            return
        done = time.monotonic()
        full = p.Metrics(
            **metrics, spoken=True,
            tts_first_chunk_ms=None if first_chunk_at is None else _ms(tts_started, first_chunk_at),
            transcript_to_first_audio_ms=None if first_chunk_at is None else _ms(u.received_at, first_chunk_at),
            transcript_to_audio_end_ms=_ms(u.received_at, done),
            speech_duration_ms=end.duration_ms,
        )
        await channel.send(full)
        logger.info(
            "utterance %s %s→%s stt_ms=%s translate_ms=%.0f tts_first_ms=%s to_first_audio_ms=%s speech_ms=%.0f",
            u.message_id, u.source_lang, u.target_lang, u.stt_latency_ms, result.latency_ms,
            full.tts_first_chunk_ms, full.transcript_to_first_audio_ms, end.duration_ms,
        )


def _ms(start: float, end: float) -> float:
    return round((end - start) * 1000, 1)


def _public(exc: Exception, limit: int = 200) -> str:
    """Error text safe to show the client: one line, bounded, no provider account details."""
    text = " ".join(str(exc).split())
    for marker in (" in organization ", " Need more tokens"):
        cut = text.find(marker)
        if cut != -1:
            text = text[:cut]
    return text if len(text) <= limit else text[: limit - 1] + "…"


def create_speech_pipeline_factory(
    settings: Settings, translator: TranslationProvider | None = None
) -> tuple[PipelineFactory, TranslationProvider]:
    """Build the per-session factory for the real pipeline. Raises ConfigError if a key is missing.

    The translation provider (and its HTTP connection pool) is shared by all sessions; the caller
    owns it and must `aclose()` it at shutdown.
    """
    prisma_config = PrismaConfig.from_settings(settings)
    timbre_config = TimbreConfig.from_settings(settings)
    shared = translator or create_translation_provider(settings)

    def factory(session: Session) -> SessionPipeline:
        return SpeechPipeline(
            session,
            prisma_config=prisma_config,
            timbre_config=timbre_config,
            translator=shared,
            speak_passthrough=settings.speak_passthrough,
        )

    return factory, shared

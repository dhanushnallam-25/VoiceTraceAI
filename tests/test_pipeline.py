"""SpeechPipeline tests.

Offline: the real pipeline, the real Prisma and Timbre *clients*, but every external service is
a TEST DOUBLE — `FakePrismaServer` and `FakeTimbreServer` on localhost and a scripted
translator. Transcripts, translations and "speech" here are canned; these tests prove ordering,
error isolation and reconnection, not recognition or translation quality.

Live (`pytest -m live`): the same pipeline behind a real uvicorn server, fed real recordings,
talking to the real Gnani and Groq APIs.
"""
from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from pathlib import Path
from typing import AsyncIterator, Sequence

import pytest
import pytest_asyncio
from websockets.asyncio.server import serve

from backend import protocol as p
from backend.audio_stream import ClientChannel
from backend.config import Settings
from backend.gnani_prisma import PrismaConfig
from backend.gnani_timbre import TimbreConfig
from backend.pipeline import SpeechPipeline, create_speech_pipeline_factory
from backend.session_manager import Session
from backend.translation_provider import (
    MockTranslationProvider,
    TranslationProvider,
    TranslationUnavailableError,
)
from tests.conftest import AUDIO_DIR, FAKE_KEY
from tests.fake_timbre import FakeTimbreServer

FRAME = bytes(1024)


class ScriptedTranslator(TranslationProvider):
    """TEST DOUBLE. Returns `EN(<text>)`-style strings; can be told to stall or fail per text."""

    name = "scripted-test"
    model = "scripted"

    def __init__(self) -> None:
        super().__init__(max_retries=0)
        self.delays: dict[str, float] = {}
        self.failures: set[str] = set()
        self.calls: list[tuple[str, str, str, tuple[str, ...]]] = []

    async def _translate(self, text, source_lang, target_lang, context: Sequence[str], repair=None) -> str:
        self.calls.append((text, source_lang, target_lang, tuple(context)))
        await asyncio.sleep(self.delays.get(text, 0))
        if text in self.failures:
            raise TranslationUnavailableError("scripted outage in organization org_secret")
        return f"{target_lang[:2].upper()}({text})" if target_lang == "en-IN" else "ಅನುವಾದ"


class Recorder:
    """Stands in for the WebSocket: records every frame the pipeline sends, in order."""

    def __init__(self) -> None:
        self.frames: list[dict | bytes] = []

    async def send_text(self, data: str) -> None:
        self.frames.append(json.loads(data))

    async def send_bytes(self, data: bytes) -> None:
        self.frames.append(data)

    @property
    def messages(self) -> list[dict]:
        return [f for f in self.frames if isinstance(f, dict)]

    def of(self, kind: str) -> list[dict]:
        return [m for m in self.messages if m["type"] == kind]

    def audio_for(self, message_id: str) -> bytes:
        out, take = b"", False
        for frame in self.frames:
            if isinstance(frame, dict):
                take = frame["type"] == "audio_chunk" and frame["message_id"] == message_id
            elif take:
                out += frame
                take = False
        return out

    async def wait_for(self, predicate, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while not predicate():
            if time.monotonic() > deadline:
                raise AssertionError(f"timed out; got {[m['type'] for m in self.messages]}")
            await asyncio.sleep(0.01)


@pytest_asyncio.fixture
async def fake_timbre() -> AsyncIterator[FakeTimbreServer]:
    fake = FakeTimbreServer()
    async with serve(fake.handler, "127.0.0.1", 0, process_request=fake.process_request) as server:
        fake.url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/api/v1/tts"
        yield fake


class Rig:
    def __init__(self, fake_prisma, fake_timbre) -> None:
        self.prisma, self.timbre = fake_prisma, fake_timbre
        self.prisma.auto_transcript_every_bytes = 4096
        self.translator: TranslationProvider = ScriptedTranslator()
        self.recorder = Recorder()
        self.session = Session(session_id="a" * 32, target_lang="en-IN")
        self.pipeline: SpeechPipeline | None = None

    async def start(self, *, api_key: str = FAKE_KEY, voices: dict | None = None, **kwargs) -> SpeechPipeline:
        self.pipeline = SpeechPipeline(
            self.session,
            prisma_config=PrismaConfig(api_key=api_key, url=self.prisma.url, max_speech_s=10, connect_timeout_s=2),
            timbre_config=TimbreConfig(api_key=FAKE_KEY, url=self.timbre.url, voices=voices or {},
                                       first_chunk_timeout_s=2, chunk_timeout_s=2),
            translator=self.translator,
            reconnect_delay_s=0.01,
            **kwargs,
        )
        await self.pipeline.start(ClientChannel(self.recorder, self.session))
        return self.pipeline

    async def speak(self, utterances: int = 1) -> None:
        """Feed enough audio for the fake STT to emit `utterances` scripted transcripts."""
        assert self.pipeline is not None
        for _ in range(utterances * 4):
            await self.pipeline.feed_audio(FRAME)

    async def done(self, count: int) -> None:
        await self.recorder.wait_for(lambda: len(self.recorder.of("metrics")) + len(self.recorder.of("error")) >= count)


@pytest_asyncio.fixture
async def rig(fake_prisma, fake_timbre) -> AsyncIterator[Rig]:
    r = Rig(fake_prisma, fake_timbre)
    yield r
    if r.pipeline is not None:
        await r.pipeline.stop()


M1, M2 = "aaaaaaaa-1", "aaaaaaaa-2"


# ------------------------------------------------------------------ happy path


async def test_audio_in_becomes_ordered_subtitles_and_speech(rig):
    rig.prisma.scripted = [("नमस्ते", "hi-IN"), ("మీరు ఎలా ఉన్నారు", "te-IN")]
    pipeline = await rig.start()
    assert pipeline.providers == p.Providers(stt="prisma-v3.0", translation="scripted-test:scripted", tts="timbre-v2.5", mock=False)
    await rig.speak(2)
    await rig.done(2)

    types = [m["type"] for m in rig.recorder.messages if m["type"] not in ("speech_state", "status")]
    per_utterance = ["translation", "audio_start", "audio_chunk", "audio_end", "metrics"]
    # each original subtitle is sent as soon as it is recognised; the rest follows in utterance order
    assert types.count("transcript_final") == 2
    assert [t for t in types if t != "transcript_final"] == per_utterance * 2
    assert [m["message_id"] for m in rig.recorder.messages if m["type"] in per_utterance] == [M1] * 5 + [M2] * 5

    first, second = rig.recorder.of("transcript_final")
    assert (first["message_id"], first["text"], first["detected_lang"]) == (M1, "नमस्ते", "hi-IN")
    assert (second["message_id"], second["detected_lang"]) == (M2, "te-IN")
    translation = rig.recorder.of("translation")[0]
    assert (translation["text"], translation["source_lang"], translation["target_lang"]) == ("EN(नमस्ते)", "hi-IN", "en-IN")
    assert translation["is_mock"] is False and translation["passthrough"] is False
    start = rig.recorder.of("audio_start")[0]
    assert (start["sample_rate"], start["format"], start["voice"]) == (24000, "pcm_s16le", "Kaveri")
    assert rig.recorder.audio_for(M1) == rig.timbre.pcm and rig.recorder.audio_for(M2) == rig.timbre.pcm
    metrics = rig.recorder.of("metrics")[0]
    assert metrics["spoken"] is True and metrics["stt_latency_ms"] == 120
    assert 0 <= metrics["transcript_to_translation_ms"] <= metrics["transcript_to_first_audio_ms"] <= metrics["transcript_to_audio_end_ms"]
    assert [m["state"] for m in rig.recorder.of("speech_state")][:2] == ["speech", "idle"]
    assert rig.recorder.of("status")[0]["code"] == "pipeline_ready"

    # what the upstream services were asked
    assert rig.prisma.handshake_headers[0]["x-max-speech-s"] == "10"
    assert set(rig.prisma.frame_sizes) == {1024}
    assert [r["text"] for r in rig.timbre.requests] == ["EN(नमस्ते)", "EN(మీరు ఎలా ఉన్నారు)"]
    assert rig.translator.calls[0] == ("नमस्ते", "hi-IN", "en-IN", ())
    assert rig.translator.calls[1][3] == ("नमस्ते",)  # earlier utterance passed as context
    assert rig.timbre.connections == 1  # one TTS connection reused


async def test_slow_translation_does_not_reorder_output(rig):
    rig.prisma.scripted = [("slow one", "hi-IN"), ("fast two", "hi-IN")]
    rig.translator.delays["slow one"] = 0.4
    await rig.start()
    await rig.speak(2)
    await rig.done(2)
    order = [(m["type"], m["message_id"]) for m in rig.recorder.messages if m["type"] in ("transcript_final", "translation", "audio_end")]
    assert order == [
        ("transcript_final", M1), ("transcript_final", M2),  # both originals shown straight away
        ("translation", M1), ("audio_end", M1),               # …but output stays in spoken order
        ("translation", M2), ("audio_end", M2),
    ]
    # the two translations overlapped rather than queueing behind each other
    assert rig.recorder.of("metrics")[1]["transcript_to_translation_ms"] >= 300


async def test_empty_transcripts_are_ignored(rig):
    rig.prisma.scripted = [("   ", None), ("real words", "hi-IN")]
    await rig.start()
    await rig.speak(2)
    await rig.done(1)
    assert [m["text"] for m in rig.recorder.of("transcript_final")] == ["real words"]
    assert rig.recorder.of("transcript_final")[0]["message_id"] == M1


# ------------------------------------------------------------------ language handling


async def test_same_language_is_subtitled_but_not_spoken(rig):
    rig.prisma.scripted = [("Hello everyone", "en-IN")]
    await rig.start()
    await rig.speak()
    await rig.done(1)
    translation = rig.recorder.of("translation")[0]
    assert (translation["text"], translation["passthrough"]) == ("Hello everyone", True)
    assert rig.recorder.of("audio_start") == [] and rig.timbre.requests == [] and rig.translator.calls == []
    assert rig.recorder.of("metrics")[0]["spoken"] is False


async def test_same_language_can_be_spoken_when_configured(rig):
    rig.prisma.scripted = [("Hello everyone", "en-IN")]
    await rig.start(speak_passthrough=True)
    await rig.speak()
    await rig.done(1)
    assert rig.timbre.requests[0]["text"] == "Hello everyone" and rig.recorder.audio_for(M1) == rig.timbre.pcm


async def test_target_language_change_applies_to_the_next_utterance(rig):
    rig.prisma.scripted = [("one", "hi-IN"), ("two", "hi-IN")]
    pipeline = await rig.start()
    await rig.speak()
    await rig.done(1)
    await pipeline.set_target_lang("kn-IN")
    await rig.speak()
    await rig.done(2)
    assert [t["target_lang"] for t in rig.recorder.of("translation")] == ["en-IN", "kn-IN"]
    assert [(r["language"], r["voice"]) for r in rig.timbre.requests] == [("en-IN", "Kaveri"), ("kn-IN", "Saanvi")]


async def test_mock_translator_is_declared_to_the_client(rig):
    rig.translator = MockTranslationProvider()
    rig.prisma.scripted = [("नमस्ते", "hi-IN")]
    pipeline = await rig.start(speak_passthrough=True)
    assert pipeline.providers.mock is True
    await rig.speak()
    await rig.recorder.wait_for(lambda: rig.recorder.of("translation"))
    translation = rig.recorder.of("translation")[0]
    assert translation["is_mock"] is True and translation["text"].startswith("[MOCK hi-IN→en-IN]")


# ------------------------------------------------------------------ failures stay local


async def test_translation_failure_is_reported_and_the_next_utterance_still_works(rig):
    rig.prisma.scripted = [("broken", "hi-IN"), ("fine", "hi-IN")]
    rig.translator.failures.add("broken")
    await rig.start()
    await rig.speak(2)
    await rig.done(2)
    error = rig.recorder.of("error")[0]
    assert (error["code"], error["message_id"], error["retryable"]) == ("translation_failed", M1, True)
    assert "org_secret" not in error["message"]  # provider account details are not forwarded
    assert [m["message_id"] for m in rig.recorder.of("translation")] == [M2]
    assert rig.recorder.audio_for(M2) == rig.timbre.pcm and rig.recorder.audio_for(M1) == b""


async def test_tts_failure_is_reported_and_the_next_utterance_still_works(rig):
    rig.prisma.scripted = [("one", "hi-IN"), ("two", "hi-IN")]
    pipeline = await rig.start(voices={"en-IN": "Nobody"})  # the fake TTS rejects this voice
    await rig.speak()
    await rig.recorder.wait_for(lambda: rig.recorder.of("metrics"))
    error = rig.recorder.of("error")[0]
    assert (error["code"], error["message_id"]) == ("tts_failed", M1)
    assert rig.recorder.of("audio_end")[0]["aborted"] is True
    assert rig.recorder.of("translation")[0]["message_id"] == M1  # the subtitle still arrived
    assert rig.recorder.of("metrics")[0]["spoken"] is False

    pipeline._timbre_config.voices.clear()  # "fix" the voice; the same session recovers
    await rig.speak()
    await rig.recorder.wait_for(lambda: len(rig.recorder.of("metrics")) == 2)
    assert rig.recorder.audio_for(M2) == rig.timbre.pcm


async def test_stt_reconnects_after_the_service_closes_the_stream(rig):
    rig.prisma.scripted = [("before", "hi-IN"), ("after", "hi-IN")]
    rig.prisma.close_after_auto_transcripts = 1  # like Gnani's 15-minute session cap
    pipeline = await rig.start()
    await rig.speak()
    await rig.recorder.wait_for(lambda: any(s["code"] == "stt_reconnected" for s in rig.recorder.of("status")))
    rig.prisma.close_after_auto_transcripts = None
    await rig.speak()
    await rig.done(2)
    codes = [s["code"] for s in rig.recorder.of("status")]
    assert codes == ["pipeline_ready", "stt_reconnecting", "stt_reconnected"]
    assert [m["text"] for m in rig.recorder.of("transcript_final")] == ["before", "after"]
    assert [m["message_id"] for m in rig.recorder.of("transcript_final")] == [M1, M2]
    assert rig.prisma.connections == 2 and pipeline.stt_connections == 2


async def test_rejected_stt_key_is_reported_once_and_not_retried(rig):
    pipeline = await rig.start(api_key="wrong")
    await asyncio.sleep(0.2)
    errors = rig.recorder.of("error")
    assert [(e["code"], e["retryable"]) for e in errors] == [("stt_rejected", False)]
    assert rig.recorder.of("status") == [] and pipeline.stt_connections == 0
    await pipeline.feed_audio(FRAME)  # audio is dropped, not an exception
    assert pipeline.dropped_audio_bytes == 1024


async def test_unreachable_stt_gives_up_after_bounded_retries(rig, fake_timbre):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        dead = f"ws://127.0.0.1:{s.getsockname()[1]}/stt"
    attempts = 0

    async def connect_once(config):
        nonlocal attempts
        attempts += 1
        from backend.gnani_prisma import PrismaStreamClient
        client = PrismaStreamClient(PrismaConfig(api_key=FAKE_KEY, url=dead, connect_timeout_s=1))
        await client.connect()
        return client

    await rig.start(stt_connect=connect_once)
    await rig.recorder.wait_for(lambda: any(e["code"] == "stt_gave_up" for e in rig.recorder.of("error")), timeout=20)
    assert attempts == 5
    assert [e["code"] for e in rig.recorder.of("error")] == ["stt_unavailable"] * 5 + ["stt_gave_up"]


async def test_long_speech_is_force_committed_when_the_service_does_not_cut_it(rig):
    rig.prisma.auto_transcript_every_bytes = None
    rig.prisma.speech_start_on_first_audio = True
    rig.prisma.transcript_text = "a very long monologue"
    rig.prisma.detected_language_code = "hi-IN"
    pipeline = await rig.start(force_commit_after_s=0.2)
    await pipeline.feed_audio(FRAME)
    await rig.done(1)
    assert rig.prisma.commits == 1 and pipeline.forced_commits == 1
    assert rig.recorder.of("transcript_final")[0]["text"] == "a very long monologue"
    assert [s["state"] for s in rig.recorder.of("speech_state")] == ["speech", "idle"]
    await asyncio.sleep(0.5)  # nothing is open any more, so no further commits are sent
    assert rig.prisma.commits == 1


async def test_no_forced_commit_when_transcripts_arrive_in_time(rig):
    rig.prisma.scripted = [("one", "hi-IN"), ("two", "hi-IN")]
    pipeline = await rig.start(force_commit_after_s=0.3)
    await rig.speak(2)
    await rig.done(2)
    await asyncio.sleep(0.5)
    assert rig.prisma.commits == 0 and pipeline.forced_commits == 0


async def test_stop_cancels_work_and_is_safe_to_repeat(rig):
    rig.prisma.scripted = [("slow", "hi-IN")]
    rig.translator.delays["slow"] = 5
    pipeline = await rig.start()
    await rig.speak()
    await rig.recorder.wait_for(lambda: rig.recorder.of("transcript_final"))
    started = time.monotonic()
    await pipeline.stop()
    await pipeline.stop()
    assert time.monotonic() - started < 1.0
    await pipeline.feed_audio(FRAME)  # after stop: ignored
    assert rig.recorder.of("translation") == []


def test_factory_requires_real_credentials(clean_env):
    from backend.config import ConfigError

    clean_env.setenv("GNANI_API_KEY", "")
    clean_env.setenv("GROQ_API_KEY", "")
    with pytest.raises(ConfigError, match="GNANI_API_KEY"):
        create_speech_pipeline_factory(Settings(_env_file=None))
    clean_env.setenv("GNANI_API_KEY", "k")
    with pytest.raises(ConfigError, match="GROQ_API_KEY"):
        create_speech_pipeline_factory(Settings(_env_file=None))
    clean_env.setenv("GROQ_API_KEY", "g")
    factory, translator = create_speech_pipeline_factory(Settings(_env_file=None))
    pipeline = factory(Session(session_id="b" * 32, target_lang="en-IN"))
    assert isinstance(pipeline, SpeechPipeline)
    assert pipeline.providers.stt == "prisma-v3.0" and pipeline.providers.translation == "groq:openai/gpt-oss-120b"
    assert pipeline._prisma_config.max_speech_s == 10.0 and pipeline._prisma_config.idle_timeout_s == 900
    assert pipeline._force_commit_after_s == 11.5


# ------------------------------------------------------------------ LIVE end to end


@pytest.fixture
def live_backend():
    """A real uvicorn server on a free port, running the real pipeline with keys from .env."""
    import uvicorn

    from backend.config import get_settings
    from backend.main import app
    from backend.session_manager import SessionManager

    settings = Settings()
    missing = settings.missing_credentials() + ([] if settings.client_token else ["VOICETRACE_CLIENT_TOKEN"])
    if missing or settings.translation_provider == "mock":
        pytest.skip(f"live pipeline test NOT run: missing {missing or 'a real translation provider'}")
    get_settings.cache_clear()
    app.state.pipeline_factory = None
    app.state.sessions = SessionManager()
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError("uvicorn did not start")
        time.sleep(0.05)
    yield port
    server.should_exit = True
    thread.join(timeout=10)


@pytest.mark.live
@pytest.mark.parametrize("clip,language", [("hi-IN_test1.ogg", "hi-IN"), ("te-IN_test2.ogg", "te-IN")])
async def test_live_recording_through_ws_yields_english_subtitles_and_speech(live_backend, clip, language, tmp_path):
    from scripts.pipeline_smoke import run_clip

    path = AUDIO_DIR / "local" / clip
    if not path.is_file():
        pytest.skip(f"{path} is missing — live pipeline test NOT run")
    settings = Settings()
    result = await run_clip(
        f"ws://127.0.0.1:{live_backend}/ws", settings.client_token.get_secret_value(), Path(path), "en-IN", tmp_path
    )
    assert result.failure is None, result.failure
    assert result.providers and result.providers["mock"] is False
    assert result.errors == [], result.errors
    assert result.utterances, "no subtitles came back"
    for u in result.utterances:
        assert u.original and u.detected_lang == language
        assert u.translation and not any("ऀ" <= ch <= "෿" for ch in u.translation)
        assert u.audio_bytes > 24_000 and not u.aborted  # more than half a second of speech
    assert result.wav_path and Path(result.wav_path).stat().st_size > 44
    if clip.startswith("te-IN"):  # ~20 s of non-stop speech must be cut by x-max-speech-s
        assert len(result.utterances) >= 2

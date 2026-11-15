"""Prisma client tests.

Offline tests run against `FakePrismaServer` (a local test double — see conftest.py) and prove
only that our client follows the documented protocol. The `live` tests at the bottom call the
real Gnani API and are the only ones that count as integration evidence.
"""
from __future__ import annotations

import json
import socket

import pytest

from backend.audio_processor import load_audio_file, silence
from backend.config import PRISMA_LANGUAGES, Settings
from backend.gnani_prisma import (
    PrismaAuthError,
    PrismaClosed,
    PrismaConfig,
    PrismaConnected,
    PrismaConnectionError,
    PrismaHandshakeError,
    PrismaOther,
    PrismaProcessing,
    PrismaProtocolError,
    PrismaServerError,
    PrismaStreamClient,
    PrismaTranscript,
    connect_with_retry,
    parse_server_message,
)
from scripts.prisma_smoke import SmokeResult, error_rates, normalise, run_smoke
from tests.conftest import FAKE_KEY, live_audio_files


def cfg(fake, **overrides) -> PrismaConfig:
    values = {"api_key": FAKE_KEY, "url": fake.url, "connect_timeout_s": 3.0}
    values.update(overrides)
    return PrismaConfig(**values)


async def collect(client: PrismaStreamClient, until_transcripts: int = 1) -> list:
    events, seen = [], 0
    async for event in client.events():
        events.append(event)
        if isinstance(event, (PrismaTranscript, PrismaServerError)):
            seen += 1
            if seen >= until_transcripts:
                await client.close()
    return events


# ------------------------------------------------------------------ config / parsing


def test_headers_use_documented_names_and_values():
    headers = PrismaConfig(api_key="k", min_silence_ms=700, max_speech_s=10, idle_timeout_s=120).headers()
    assert headers == {
        "x-api-key-id": "k",
        "model": "prisma-v3.0",
        "language_code": "indic-auto",
        "x-sample-rate": "16000",
        "format": "verbatim",
        "x-min-silence-ms": "700",
        "x-max-speech-s": "10",
        "x-idle-timeout-sec": "120",
    }


def test_config_validation_and_secret_hidden_from_repr():
    assert "sekret" not in repr(PrismaConfig(api_key="sekret"))
    with pytest.raises(ValueError):
        PrismaConfig(api_key="")
    with pytest.raises(ValueError):
        PrismaConfig(api_key="k", sample_rate=22_050)
    with pytest.raises(ValueError):
        PrismaConfig(api_key="k", language_code="xx-XX")


def test_parse_documented_v3_transcript_example():
    # Verbatim example from the docs ("Server messages" → `transcript`).
    raw = json.dumps({
        "type": "transcript",
        "text": "ఈ రోజు మీటింగ్ చాలా ముఖ్యం",
        "detected_language_code": "te-IN",
        "audio_duration_ms": 2340.0,
        "segment_id": "122d91d1-seg-1",
        "segment_index": 1,
        "latency": 380,
        "timestamp": "2026-10-22T12:36:53.400Z",
    })
    event = parse_server_message(raw, 1.0)
    assert isinstance(event, PrismaTranscript)
    assert event.text == "ఈ రోజు మీటింగ్ చాలా ముఖ్యం"
    assert (event.detected_language_code, event.segment_id, event.segment_index) == ("te-IN", "122d91d1-seg-1", 1)
    assert (event.audio_duration_ms, event.server_latency_ms, event.is_final) == (2340.0, 380.0, True)


def test_parse_other_frames_and_garbage():
    assert isinstance(parse_server_message('{"type":"processing"}', 0), PrismaProcessing)
    assert parse_server_message('{"type":"error","message":"boom"}', 0).message == "boom"
    other = parse_server_message('{"type":"settings_updated","config":{}}', 0)
    assert isinstance(other, PrismaOther) and other.type == "settings_updated"
    v25 = parse_server_message('{"type":"transcript","text":"hi"}', 0)  # no detected language
    assert v25.detected_language_code is None and v25.segment_id is None
    for bad in ("not json", "[]", '{"no":"type"}', b"\x00\x01"):
        with pytest.raises(PrismaProtocolError):
            parse_server_message(bad, 0)


# ------------------------------------------------------------------ client vs fake server


async def test_connect_sends_headers_and_gets_connected(fake_prisma):
    async with PrismaStreamClient(cfg(fake_prisma, language_code="hi-IN,en-IN")) as client:
        assert isinstance(client.connected, PrismaConnected)
        assert client.connected.request_id == "fake-req"
        assert client.connected.chunk_size == 512
        assert client.connect_duration_s is not None and client.is_open
    sent = fake_prisma.handshake_headers[0]
    assert sent["x-api-key-id"] == FAKE_KEY
    assert sent["model"] == "prisma-v3.0"
    assert sent["language_code"] == "hi-IN,en-IN"
    assert sent["x-sample-rate"] == "16000"


async def test_audio_is_reframed_to_1024_bytes_and_transcript_returned(fake_prisma):
    async with PrismaStreamClient(cfg(fake_prisma)) as client:
        await client.send_audio(b"\x01\x00" * 350)   # 700 bytes: nothing complete yet
        await client.send_audio(b"\x01\x00" * 900)   # 2,500 total → 2 frames + 452 pending
        await client.commit()                          # flushes the padded tail, then commit
        events = await collect(client)
    assert fake_prisma.frame_sizes == [1024, 1024, 1024]
    assert client.frames_sent == 3 and fake_prisma.commits == 1
    kinds = [type(e) for e in events]
    assert kinds == [PrismaProcessing, PrismaTranscript, PrismaClosed]
    transcript = events[1]
    assert transcript.text == "[FAKE] canned transcript"
    assert transcript.detected_language_code == "kn-IN"
    assert transcript.segment_id == "fake-req-seg-1"


async def test_duplicate_segments_are_dropped(fake_prisma):
    fake_prisma.duplicate_transcripts = True
    async with PrismaStreamClient(cfg(fake_prisma)) as client:
        await client.send_audio(silence(0.1))
        await client.commit()
        await client.commit()
        events = await collect(client, until_transcripts=2)
    ids = [e.segment_id for e in events if isinstance(e, PrismaTranscript)]
    assert ids == ["fake-req-seg-1", "fake-req-seg-2"]
    assert client.duplicates_dropped >= 1


async def test_invalid_key_raises_auth_error_and_is_not_retried(fake_prisma):
    with pytest.raises(PrismaAuthError) as info:
        await connect_with_retry(cfg(fake_prisma, api_key="wrong"), max_attempts=3, base_delay_s=0.01)
    assert info.value.status_code == 401 and not info.value.retryable
    assert fake_prisma.handshake_headers == []  # never got past HTTP


async def test_error_frame_keeps_session_open(fake_prisma):
    fake_prisma.error_on_commit = True
    async with PrismaStreamClient(cfg(fake_prisma)) as client:
        await client.commit()
        events = await collect(client)
    assert isinstance(events[0], PrismaServerError) and events[0].message == "utterance failed"


async def test_server_close_is_reported_as_closed_event(fake_prisma):
    fake_prisma.close_after_connected = 1001
    async with PrismaStreamClient(cfg(fake_prisma)) as client:
        events = [e async for e in client.events()]
        assert not client.is_open
        with pytest.raises(PrismaConnectionError):
            await client.send_audio(bytes(1024))
    assert isinstance(events[-1], PrismaClosed) and events[-1].code == 1001


async def test_handshake_error_frame_raises(fake_prisma, monkeypatch):
    config = cfg(fake_prisma)
    headers = config.headers()
    del headers["language_code"]
    monkeypatch.setattr(PrismaConfig, "headers", lambda self: headers)
    with pytest.raises(PrismaHandshakeError, match="language_code is required"):
        await PrismaStreamClient(config).connect()


async def test_unreachable_server_is_retryable_connection_error():
    with socket.socket() as s:  # grab a port nobody is listening on
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    config = PrismaConfig(api_key="k", url=f"ws://127.0.0.1:{port}/x", connect_timeout_s=2.0)
    with pytest.raises(PrismaConnectionError) as info:
        await connect_with_retry(config, max_attempts=2, base_delay_s=0.01)
    assert info.value.retryable


async def test_smoke_runner_against_fake_server(fake_prisma, tmp_path):
    import numpy as np
    import soundfile as sf

    path = tmp_path / "tone.wav"
    sf.write(path, (0.3 * np.sin(np.arange(8000) * 0.2)).astype("float32"), 16_000)
    audio = load_audio_file(path)
    result = SmokeResult(str(path), audio.duration_s, -10.0, "indic-auto", "prisma-v3.0")
    await run_smoke(cfg(fake_prisma), audio, result, trailing_silence_s=0.1, tail_wait_s=0.5)
    assert result.authenticated and result.websocket_connected
    assert result.transcript == "[FAKE] canned transcript"
    assert result.detected_languages == ["kn-IN"]
    assert set(fake_prisma.frame_sizes) == {1024}

    bad = SmokeResult(str(path), audio.duration_s, -10.0, "indic-auto", "prisma-v3.0")
    await run_smoke(cfg(fake_prisma, api_key="wrong"), audio, bad)
    assert (bad.authenticated, bad.websocket_connected, bad.failure_kind) == (False, False, "auth")
    assert not bad.transcribed


def test_error_rate_scoring():
    assert normalise("  Hello,   WORLD! ") == "hello world"
    assert error_rates("ನಮಸ್ಕಾರ, ಹೇಗಿದ್ದೀರಿ?", "ನಮಸ್ಕಾರ ಹೇಗಿದ್ದೀರಿ") == (0.0, 0.0)
    wer, cer = error_rates("one two three four", "one two tree four")
    assert wer == 0.25 and 0 < cer < 0.1


# ------------------------------------------------------------------ LIVE (real Gnani API)


@pytest.mark.live
@pytest.mark.parametrize("audio_path", live_audio_files() or [None], ids=lambda p: p.name if p else "no-audio")
async def test_live_prisma_transcribes_real_audio(audio_path):
    settings = Settings()
    if settings.gnani_api_key is None:
        pytest.skip("GNANI_API_KEY is not set — live Prisma test NOT run")
    if audio_path is None:
        pytest.skip("no speech clip in tests/fixtures/audio — live Prisma test NOT run")

    audio = load_audio_file(audio_path)
    config = PrismaConfig.from_settings(settings, language_code="indic-auto")
    result = SmokeResult(str(audio_path), audio.duration_s, 0.0, config.language_code, config.model)
    await run_smoke(config, audio, result)

    assert result.authenticated, result.failure
    assert result.websocket_connected, result.failure
    assert result.transcribed, f"no transcript; errors={result.server_errors} failure={result.failure}"
    assert result.detected_languages, "Prisma v3.0 did not return detected_language_code"
    assert set(result.detected_languages) <= set(PRISMA_LANGUAGES)
    expected = audio_path.name.split("_", 1)[0]
    if expected in PRISMA_LANGUAGES:
        assert expected in result.detected_languages

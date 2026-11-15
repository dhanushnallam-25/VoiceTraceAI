"""Timbre client tests.

Offline tests use `FakeTimbreServer` (a local test double — see fake_timbre.py) and prove only
that our client follows the protocol. The `live` tests at the bottom call the real Gnani API.
"""
from __future__ import annotations

from typing import AsyncIterator

import pytest
import pytest_asyncio
import soundfile as sf
from websockets.asyncio.server import serve

from backend.audio_processor import rms_dbfs, write_wav
from backend.config import TIMBRE_V25_VOICES, Settings
from backend.gnani_timbre import (
    TimbreAuthError,
    TimbreClient,
    TimbreConfig,
    TimbreConnectionError,
    TimbreSynthesisError,
)
from tests.fake_timbre import FAKE_KEY, FakeTimbreServer


@pytest_asyncio.fixture
async def fake_timbre() -> AsyncIterator[FakeTimbreServer]:
    fake = FakeTimbreServer()
    async with serve(fake.handler, "127.0.0.1", 0, process_request=fake.process_request) as server:
        port = server.sockets[0].getsockname()[1]
        fake.url = f"ws://127.0.0.1:{port}/api/v1/tts"
        yield fake


def cfg(fake: FakeTimbreServer, **overrides) -> TimbreConfig:
    values = {
        "api_key": FAKE_KEY,
        "url": fake.url,
        "connect_timeout_s": 3.0,
        "first_chunk_timeout_s": 2.0,
        "chunk_timeout_s": 2.0,
    }
    values.update(overrides)
    return TimbreConfig(**values)


# ------------------------------------------------------------------ config / request building


def test_request_matches_documented_structure():
    request = TimbreConfig(api_key="k").build_request("Hello", "en-IN")
    assert request == {
        "text": "Hello",
        "voice": "Kaveri",
        "model": "timbre-v2.5",
        "language": "en-IN",
        "speed": 1.0,
        "audio_config": {
            "sample_rate": 24000,
            "num_channels": 1,
            "sample_width": 2,
            "encoding": "linear_pcm",
            "container": "raw",
        },
    }


def test_default_voices_come_from_the_v25_catalog():
    config = TimbreConfig(api_key="k")
    assert config.voice_for("en-IN") == "Kaveri" and config.voice_for("kn-IN") == "Saanvi"
    for language, voices in TIMBRE_V25_VOICES.items():
        assert config.voice_for(language) in voices
    assert TimbreConfig(api_key="k", voices={"kn-IN": "Kavin"}).voice_for("kn-IN") == "Kavin"
    assert config.build_request("x", "auto", voice="Poorvi")["language"] == "auto"
    with pytest.raises(ValueError, match="no default voice"):
        config.build_request("x", "auto")
    with pytest.raises(ValueError, match="no default voice"):  # v2.5 voices are invalid on v3.0
        TimbreConfig(api_key="k", model="timbre-v3.0").voice_for("en-IN")


def test_config_validation_and_secret_hidden():
    assert "sekret" not in repr(TimbreConfig(api_key="sekret"))
    for bad in ({"api_key": ""}, {"sample_rate": 12345}, {"model": "timbre-v1"}, {"speed": 2.0}):
        with pytest.raises(ValueError):
            TimbreConfig(**({"api_key": "k"} | bad))
    config = TimbreConfig(api_key="k")
    with pytest.raises(ValueError, match="empty"):
        config.build_request("   ", "en-IN")
    with pytest.raises(ValueError, match="unsupported Timbre language"):
        config.build_request("hi", "fr-FR")


def test_settings_feed_timbre_config(clean_env):
    clean_env.setenv("GNANI_API_KEY", "k")
    clean_env.setenv("TIMBRE_SAMPLE_RATE", "16000")
    clean_env.setenv("TIMBRE_VOICES", '{"kn-IN": "Kavin"}')
    config = TimbreConfig.from_settings(Settings(_env_file=None))
    assert (config.sample_rate, config.model, config.voice_for("kn-IN")) == (16000, "timbre-v2.5", "Kavin")
    clean_env.setenv("TIMBRE_SAMPLE_RATE", "12345")
    with pytest.raises(ValueError):
        Settings(_env_file=None)


# ------------------------------------------------------------------ client vs fake server


async def test_stream_yields_pcm_chunks_in_order(fake_timbre):
    async with TimbreClient(cfg(fake_timbre)) as client:
        chunks = [c async for c in client.stream("Hello", "en-IN")]
        stats = client.last_stats
    assert b"".join(chunks) == fake_timbre.pcm
    assert [len(c) for c in chunks[:2]] == [512, 1024]
    assert stats.completed and stats.request_id == "fake-tts"
    assert stats.chunk_count == len(chunks) and stats.audio_bytes == 4096
    assert stats.first_chunk_ms is not None and stats.total_ms >= stats.first_chunk_ms
    assert abs(stats.audio_duration_s - 4096 / 2 / 24000) < 1e-9
    assert fake_timbre.requests[0]["voice"] == "Kaveri"
    assert fake_timbre.requests[0]["audio_config"]["container"] == "raw"


async def test_odd_sized_chunks_are_realigned_to_whole_samples(fake_timbre):
    fake_timbre.chunk_sizes = (511, 1025, 3)
    async with TimbreClient(cfg(fake_timbre)) as client:
        chunks = [c async for c in client.stream("Hello", "en-IN")]
    assert all(len(c) % 2 == 0 for c in chunks)
    assert b"".join(chunks) == fake_timbre.pcm


@pytest.mark.parametrize("trailing", [True, False])
async def test_connection_is_reused_for_sequential_requests(fake_timbre, trailing):
    fake_timbre.send_trailing_complete = trailing
    async with TimbreClient(cfg(fake_timbre)) as client:
        first = await client.synthesize("Hello", "en-IN")
        second = await client.synthesize("ನಮಸ್ಕಾರ", "kn-IN")
    assert first.pcm == second.pcm == fake_timbre.pcm
    assert fake_timbre.connections == 1
    assert [r["voice"] for r in fake_timbre.requests] == ["Kaveri", "Saanvi"]
    assert fake_timbre.requests[1]["text"] == "ನಮಸ್ಕಾರ"


async def test_error_frame_raises_and_connection_stays_usable(fake_timbre):
    async with TimbreClient(cfg(fake_timbre)) as client:
        with pytest.raises(TimbreSynthesisError, match="Voice 'Nobody' is not supported"):
            await client.synthesize("Hello", "en-IN", voice="Nobody")
        assert client.is_open
        audio = await client.synthesize("Hello", "en-IN")
    assert audio.pcm == fake_timbre.pcm and fake_timbre.connections == 1


async def test_invalid_key_raises_auth_error(fake_timbre):
    with pytest.raises(TimbreAuthError) as info:
        await TimbreClient(cfg(fake_timbre, api_key="wrong")).connect()
    assert info.value.status_code == 401 and not info.value.retryable


async def test_server_close_mid_stream_raises_then_next_call_reconnects(fake_timbre):
    fake_timbre.close_mid_stream = True
    client = TimbreClient(cfg(fake_timbre))
    with pytest.raises(TimbreConnectionError, match="closed mid-request"):
        await client.synthesize("Hello", "en-IN")
    assert not client.is_open
    fake_timbre.close_mid_stream = False
    audio = await client.synthesize("Hello", "en-IN")  # transparently reconnects
    await client.close()
    assert audio.pcm == fake_timbre.pcm and fake_timbre.connections == 2


async def test_stalled_server_times_out_and_drops_connection(fake_timbre):
    fake_timbre.stall_after_start = True
    client = TimbreClient(cfg(fake_timbre, first_chunk_timeout_s=0.3))
    with pytest.raises(TimbreConnectionError, match="sent nothing"):
        await client.synthesize("Hello", "en-IN")
    assert not client.is_open


async def test_abandoned_stream_closes_connection_so_next_request_is_clean(fake_timbre):
    client = TimbreClient(cfg(fake_timbre))
    stream = client.stream("Hello", "en-IN")
    await stream.__anext__()
    await stream.aclose()
    assert not client.is_open
    audio = await client.synthesize("Hello", "en-IN")
    await client.close()
    assert audio.pcm == fake_timbre.pcm


async def test_synthesised_pcm_round_trips_through_wav(fake_timbre, tmp_path):
    async with TimbreClient(cfg(fake_timbre)) as client:
        audio = await client.synthesize("Hello", "en-IN")
    path = write_wav(tmp_path / "out" / "x.wav", audio.pcm, audio.sample_rate)
    info = sf.info(str(path))
    assert (info.format, info.subtype, info.channels, info.samplerate) == ("WAV", "PCM_16", 1, 24000)
    data, _ = sf.read(str(path), dtype="int16")
    assert data.tobytes() == audio.pcm


# ------------------------------------------------------------------ LIVE (real Gnani API)


@pytest.mark.live
@pytest.mark.parametrize("language", ["en-IN", "kn-IN"])
async def test_live_timbre_speaks_and_prisma_understands_it(language, tmp_path):
    from scripts.timbre_smoke import DEFAULT_TEXTS, TtsResult, stt_round_trip, synthesise_one

    settings = Settings()
    if settings.gnani_api_key is None:
        pytest.skip("GNANI_API_KEY is not set — live Timbre test NOT run")
    config = TimbreConfig.from_settings(settings)
    result = TtsResult(language=language, text=DEFAULT_TEXTS[language])
    async with TimbreClient(config) as client:
        pcm = await synthesise_one(client, config, result, tmp_path)

    assert result.ok, f"({result.failure_kind}) {result.failure}"
    assert pcm is not None and rms_dbfs(pcm) > -40
    assert (result.wav_sample_rate, result.wav_channels, result.wav_subtype) == (config.sample_rate, 1, "PCM_16")
    assert 1.0 < result.wav_duration_s < 30.0
    assert result.first_chunk_ms is not None and result.first_chunk_ms < 5000

    # Intelligibility + sample-rate sanity: at the wrong rate Prisma could not read it back.
    await stt_round_trip(settings, result, pcm, config.sample_rate)
    assert result.stt_failure is None, result.stt_failure
    assert result.stt_language == [language]
    assert result.stt_cer < 0.35, f"Prisma heard: {result.stt_text!r}"

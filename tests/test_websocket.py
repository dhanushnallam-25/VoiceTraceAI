"""`/ws` transport tests, run against the real FastAPI app through Starlette's test client.

`ScriptedPipeline` is a TEST DOUBLE that stands in for the speech pipeline: after one second of
audio it emits a fixed transcript, translation and a generated tone. It exists to exercise the
transport (ordering, framing, teardown). Its "subtitles" and "audio" are not real AI output.
"""
from __future__ import annotations

import json
import math
import struct
from typing import AsyncIterator

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from backend import protocol as p
from backend.audio_stream import ClientChannel
from backend.config import get_settings
from backend.main import app
from backend.pipeline import SessionPipeline, TransportOnlyPipeline
from backend.session_manager import Session, SessionManager
from backend.websocket_manager import origin_allowed

TOKEN = "local-test-token"
EXTENSION_ORIGIN = "chrome-extension://abcdefghijklmnopabcdefghijklmnop"
ONE_SECOND = bytes(32_000)  # 16 kHz mono 16-bit


def tone(seconds: float, rate: int = 24_000) -> bytes:
    return b"".join(struct.pack("<h", int(8000 * math.sin(i * 0.2))) for i in range(int(seconds * rate)))


class ScriptedPipeline(SessionPipeline):
    providers = p.Providers(stt="scripted-test", translation="scripted-test", tts="scripted-test", mock=True)
    instances: list["ScriptedPipeline"] = []
    tts_chunk_sizes: tuple[int, ...] = (1000, 3000, 7001)  # awkward sizes on purpose
    fail_tts_after_chunks: int | None = None
    crash_on_feed = False

    def __init__(self, session: Session) -> None:
        self.session = session
        self.channel: ClientChannel | None = None
        self.target_lang = session.target_lang
        self.buffered = 0
        self.stopped = False
        ScriptedPipeline.instances.append(self)

    async def start(self, channel: ClientChannel) -> None:
        self.channel = channel

    async def set_target_lang(self, target_lang: str) -> None:
        self.target_lang = target_lang

    async def stop(self) -> None:
        self.stopped = True

    async def _tts(self) -> AsyncIterator[bytes]:
        pcm, offset, i = tone(0.5), 0, 0
        while offset < len(pcm):
            if self.fail_tts_after_chunks is not None and i >= self.fail_tts_after_chunks:
                raise RuntimeError("scripted TTS failure")
            size = self.tts_chunk_sizes[i % len(self.tts_chunk_sizes)]
            yield pcm[offset : offset + size]
            offset += size
            i += 1

    async def feed_audio(self, pcm: bytes) -> None:
        if self.crash_on_feed:
            raise RuntimeError("scripted pipeline failure")
        assert self.channel is not None
        self.buffered += len(pcm)
        if self.buffered < len(ONE_SECOND):
            return
        self.buffered = 0
        sid, mid = self.session.session_id, self.session.next_message_id()
        await self.channel.send(p.SpeechState(session_id=sid, state="transcribing"))
        await self.channel.send(p.TranscriptFinal(session_id=sid, message_id=mid, text="[SCRIPTED] नमस्ते", detected_lang="hi-IN"))
        await self.channel.send(p.Translation(
            session_id=sid, message_id=mid, text="[SCRIPTED] Hello", source_lang="hi-IN",
            target_lang=self.target_lang, provider="scripted-test", is_mock=True,
        ))
        try:
            await self.channel.send_utterance_audio(mid, self._tts(), 24_000, voice="tone", is_mock=True)
        except RuntimeError as exc:
            await self.channel.send_error("tts_failed", str(exc), retryable=True, message_id=mid)


@pytest.fixture
def client(clean_env):
    clean_env.setenv("VOICETRACE_CLIENT_TOKEN", TOKEN)
    clean_env.setenv("VOICETRACE_ALLOWED_ORIGINS", "[]")
    clean_env.setenv("VOICETRACE_HELLO_TIMEOUT_S", "0.5")
    get_settings.cache_clear()
    ScriptedPipeline.instances = []
    ScriptedPipeline.fail_tts_after_chunks = None
    ScriptedPipeline.crash_on_feed = False
    app.state.sessions = SessionManager(max_sessions=2)
    app.state.pipeline_factory = ScriptedPipeline
    with TestClient(app) as test_client:
        yield test_client
    app.state.pipeline_factory = None
    app.state.sessions = SessionManager()
    get_settings.cache_clear()


def hello(**overrides) -> dict:
    return {"type": "hello", "token": TOKEN, "target_lang": "en-IN", "client_version": "test"} | overrides


def connect(client: TestClient, origin: str | None = EXTENSION_ORIGIN):
    return client.websocket_connect("/ws", headers={"origin": origin} if origin else {})


def open_session(ws, **overrides) -> dict:
    ws.send_json(hello(**overrides))
    ready = ws.receive_json()
    assert ready["type"] == "ready", ready
    return ready


def expect_close(ws) -> int:
    with pytest.raises(WebSocketDisconnect) as info:
        ws.receive_json()
    return info.value.code


# ------------------------------------------------------------------ handshake / auth


def test_hello_ready_handshake(client):
    with connect(client) as ws:
        ready = open_session(ws, target_lang="kn-IN")
        assert ready["protocol_version"] == 1 and ready["target_lang"] == "kn-IN"
        assert len(ready["session_id"]) == 32
        assert (ready["audio_in_sample_rate"], ready["audio_in_format"]) == (16000, "pcm_s16le")
        assert ready["providers"]["mock"] is True  # the scripted test pipeline declares itself a mock
        assert client.get("/health").json()["active_sessions"] == 1
    assert client.get("/health").json()["active_sessions"] == 0
    assert ScriptedPipeline.instances[0].stopped


def test_wrong_token_is_rejected_with_4401(client):
    with connect(client) as ws:
        ws.send_json(hello(token="wrong"))
        error = ws.receive_json()
        assert (error["type"], error["code"]) == ("error", "unauthorized")
        assert TOKEN not in json.dumps(error)
        assert expect_close(ws) == p.CLOSE_UNAUTHORIZED
    assert ScriptedPipeline.instances == [] and app.state.sessions.active_count == 0


def test_unconfigured_server_token_fails_closed(client, clean_env):
    clean_env.setenv("VOICETRACE_CLIENT_TOKEN", "")
    get_settings.cache_clear()
    with connect(client) as ws:
        ws.send_json(hello(token="anything"))
        assert ws.receive_json()["code"] == "server_token_not_configured"
        assert expect_close(ws) == p.CLOSE_UNAUTHORIZED


@pytest.mark.parametrize("first_frame", [
    {"type": "ping"},
    {"type": "hello", "token": TOKEN, "target_lang": "xx-XX"},
    {"type": "hello", "token": TOKEN, "target_lang": "en-IN", "sample_rate": 48000},
])
def test_bad_first_message_is_rejected_with_4400(client, first_frame):
    with connect(client) as ws:
        ws.send_json(first_frame)
        assert ws.receive_json()["type"] == "error"
        assert expect_close(ws) == p.CLOSE_PROTOCOL_ERROR


def test_audio_before_hello_is_rejected(client):
    with connect(client) as ws:
        ws.send_bytes(bytes(1024))
        assert ws.receive_json()["code"] == "hello_required"
        assert expect_close(ws) == p.CLOSE_PROTOCOL_ERROR


def test_silent_client_times_out_with_4408(client):
    with connect(client) as ws:
        assert ws.receive_json()["code"] == "hello_timeout"
        assert expect_close(ws) == p.CLOSE_HELLO_TIMEOUT


@pytest.mark.parametrize("origin", ["https://evil.example", "http://localhost:3000", "null"])
def test_web_page_origins_are_refused_before_the_socket_opens(client, origin):
    with pytest.raises(WebSocketDisconnect):
        with connect(client, origin=origin):
            pass
    assert ScriptedPipeline.instances == []


def test_origin_rules(client, clean_env):
    assert origin_allowed(None, []) and origin_allowed(EXTENSION_ORIGIN, [])
    assert not origin_allowed("https://meet.google.com", [])
    assert origin_allowed(EXTENSION_ORIGIN, [EXTENSION_ORIGIN])
    assert not origin_allowed("chrome-extension://someoneelse", [EXTENSION_ORIGIN])
    # allow-list from the environment is enforced end to end
    clean_env.setenv("VOICETRACE_ALLOWED_ORIGINS", json.dumps([EXTENSION_ORIGIN]))
    get_settings.cache_clear()
    with connect(client) as ws:
        open_session(ws)
    with pytest.raises(WebSocketDisconnect):
        with connect(client, origin="chrome-extension://someoneelse"):
            pass
    with connect(client, origin=None) as ws:  # scripts without an Origin still need the token
        open_session(ws)


def test_session_limit_returns_4429(client):
    with connect(client) as a, connect(client) as b:
        open_session(a), open_session(b)
        with connect(client) as c:
            c.send_json(hello())
            assert c.receive_json()["code"] == "too_many_sessions"
            assert expect_close(c) == p.CLOSE_TOO_MANY_SESSIONS


# ------------------------------------------------------------------ control messages


def test_ping_pong_config_update_and_stop(client):
    with connect(client) as ws:
        open_session(ws)
        ws.send_json({"type": "ping", "t": 123.5})
        assert ws.receive_json() == {"type": "pong", "t": 123.5}
        ws.send_json({"type": "config_update", "target_lang": "ta-IN"})
        status = ws.receive_json()
        assert (status["type"], status["code"]) == ("status", "config_updated")
        assert ScriptedPipeline.instances[0].target_lang == "ta-IN"
        ws.send_json({"type": "stop"})
        assert expect_close(ws) == p.CLOSE_NORMAL
    assert ScriptedPipeline.instances[0].stopped


def test_bad_messages_get_errors_and_the_session_survives_until_the_limit(client):
    with connect(client) as ws:
        open_session(ws)
        ws.send_text("not json")
        assert ws.receive_json()["code"] == "invalid_message"
        ws.send_json(hello())
        assert ws.receive_json()["code"] == "unexpected_hello"
        ws.send_bytes(bytes(1023))
        assert ws.receive_json()["code"] == "invalid_audio"
        ws.send_bytes(bytes(p.MAX_AUDIO_FRAME_BYTES + 2))
        assert ws.receive_json()["code"] == "audio_frame_too_large"
        ws.send_json({"type": "ping"})  # still alive after four errors
        assert ws.receive_json()["type"] == "pong"
        ws.send_text("{}")
        assert ws.receive_json()["type"] == "error"
        assert expect_close(ws) == p.CLOSE_PROTOCOL_ERROR  # fifth error


# ------------------------------------------------------------------ audio in → subtitles + audio out


def read_utterance(ws) -> tuple[list[dict], bytes]:
    """Read one scripted utterance: returns (json messages, concatenated audio)."""
    messages, audio = [], b""
    while True:
        message = ws.receive_json()
        messages.append(message)
        if message["type"] == "audio_chunk":
            payload = ws.receive_bytes()  # the binary frame always follows its announcement
            assert len(payload) == message["byte_length"]
            audio += payload
        if message["type"] in ("audio_end", "error"):
            if message["type"] == "audio_end" and message["aborted"]:
                continue  # an error message follows
            return messages, audio


def test_audio_in_produces_ordered_subtitles_and_audio_out(client):
    with connect(client) as ws:
        ready = open_session(ws)
        for _ in range(31):  # 31 × 1,024 B ≈ 0.99 s: not enough yet
            ws.send_bytes(bytes(1024))
        ws.send_json({"type": "ping"})
        assert ws.receive_json()["type"] == "pong"  # nothing else was emitted
        ws.send_bytes(bytes(1024))
        messages, audio = read_utterance(ws)

    types = [m["type"] for m in messages]
    assert types[:4] == ["speech_state", "transcript_final", "translation", "audio_start"]
    assert types[-1] == "audio_end" and set(types[4:-1]) == {"audio_chunk"}
    sid, mid = ready["session_id"], f"{ready['session_id'][:8]}-1"
    assert all(m["session_id"] == sid for m in messages)
    assert all(m["message_id"] == mid for m in messages[1:])
    final, translation, start, end = messages[1], messages[2], messages[3], messages[-1]
    assert (final["text"], final["detected_lang"]) == ("[SCRIPTED] नमस्ते", "hi-IN")
    assert (translation["text"], translation["target_lang"], translation["is_mock"]) == ("[SCRIPTED] Hello", "en-IN", True)
    assert (start["sample_rate"], start["channels"], start["format"]) == (24000, 1, "pcm_s16le")
    # audio is re-cut into 100 ms pieces, in order, byte-identical to what the pipeline produced
    chunks = [m for m in messages if m["type"] == "audio_chunk"]
    assert [c["seq"] for c in chunks] == list(range(len(chunks)))
    assert [c["byte_length"] for c in chunks] == [4800] * 5
    assert audio == tone(0.5)
    assert (end["chunks"], end["total_bytes"], end["duration_ms"], end["aborted"]) == (5, 24000, 500.0, False)
    session_stats = ScriptedPipeline.instances[0].session
    assert (session_stats.audio_frames_in, session_stats.audio_bytes_in, session_stats.audio_bytes_out) == (32, 32768, 24000)


def test_two_utterances_get_distinct_message_ids_and_do_not_interleave(client):
    with connect(client) as ws:
        ready = open_session(ws)
        ws.send_bytes(ONE_SECOND)
        ws.send_bytes(ONE_SECOND)
        first, audio1 = read_utterance(ws)
        second, audio2 = read_utterance(ws)
    prefix = ready["session_id"][:8]
    assert {m["message_id"] for m in first[1:]} == {f"{prefix}-1"}
    assert {m["message_id"] for m in second[1:]} == {f"{prefix}-2"}
    assert audio1 == audio2 == tone(0.5)


def test_tts_failure_midway_sends_aborted_audio_end_then_error_and_session_continues(client):
    ScriptedPipeline.fail_tts_after_chunks = 2
    with connect(client) as ws:
        open_session(ws)
        ws.send_bytes(ONE_SECOND)
        messages, _ = read_utterance(ws)
        end, error = messages[-2], messages[-1]
        assert end["type"] == "audio_end" and end["aborted"] is True
        assert (error["type"], error["code"], error["retryable"]) == ("error", "tts_failed", True)
        assert error["message_id"] == end["message_id"]
        ScriptedPipeline.fail_tts_after_chunks = None
        ws.send_bytes(ONE_SECOND)  # the next utterance works
        messages, audio = read_utterance(ws)
        assert messages[-1]["aborted"] is False and audio == tone(0.5)


def test_pipeline_crash_is_reported_and_does_not_kill_the_session(client):
    ScriptedPipeline.crash_on_feed = True
    with connect(client) as ws:
        open_session(ws)
        ws.send_bytes(bytes(1024))
        error = ws.receive_json()
        assert (error["code"], error["retryable"]) == ("pipeline_error", True)
        assert "scripted pipeline failure" not in json.dumps(error)  # internals are not leaked
        ws.send_json({"type": "ping"})
        assert ws.receive_json()["type"] == "pong"


def test_abrupt_disconnect_tears_the_session_down(client):
    with connect(client) as ws:
        open_session(ws)
        ws.send_bytes(bytes(1024))
    assert ScriptedPipeline.instances[0].stopped
    assert app.state.sessions.active_count == 0
    with connect(client) as ws:  # and a new session can start straight away
        assert open_session(ws)["session_id"] != ScriptedPipeline.instances[0].session.session_id


def test_default_pipeline_says_plainly_that_nothing_is_processed(client):
    app.state.pipeline_factory = TransportOnlyPipeline
    with connect(client) as ws:
        ready = open_session(ws)
        assert ready["providers"] == {"stt": "none", "translation": "none", "tts": "none", "mock": False}
        status = ws.receive_json()
        assert (status["type"], status["code"]) == ("status", "transport_only")
        ws.send_bytes(ONE_SECOND)
        ws.send_json({"type": "ping"})
        assert ws.receive_json()["type"] == "pong"  # audio accepted, nothing fabricated in response

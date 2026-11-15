from __future__ import annotations

import json

import pytest

from backend import protocol as p
from backend.session_manager import SessionManager, TooManySessionsError


def parse(obj: dict) -> object:
    return p.parse_client_message(json.dumps(obj))


def test_hello_is_parsed_and_token_hidden_from_repr():
    hello = parse({"type": "hello", "token": "tok-secret", "target_lang": "en-IN", "client_version": "0.1.0"})
    assert isinstance(hello, p.Hello)
    assert (hello.target_lang, hello.client_version, hello.sample_rate, hello.protocol_version) == ("en-IN", "0.1.0", 16000, 1)
    assert "tok-secret" not in repr(hello)


@pytest.mark.parametrize("message,expected", [
    ({"type": "ping", "t": 12.5}, p.Ping),
    ({"type": "ping"}, p.Ping),
    ({"type": "stop"}, p.Stop),
    ({"type": "config_update", "target_lang": "kn-IN"}, p.ConfigUpdate),
    ({"type": "stop", "extra_field_from_newer_client": 1}, p.Stop),  # unknown fields are ignored
])
def test_valid_client_messages(message, expected):
    assert isinstance(parse(message), expected)


@pytest.mark.parametrize("message,fragment", [
    ({"type": "hello", "target_lang": "en-IN"}, "token"),
    ({"type": "hello", "token": "", "target_lang": "en-IN"}, "token"),
    ({"type": "hello", "token": "t", "target_lang": "fr-FR"}, "unsupported target_lang"),
    ({"type": "hello", "token": "t", "target_lang": "en-IN", "sample_rate": 48000}, "sample_rate must be 16000"),
    ({"type": "hello", "token": "t", "target_lang": "en-IN", "protocol_version": 99}, "not supported"),
    ({"type": "config_update", "target_lang": "indic-auto"}, "unsupported target_lang"),
    ({"type": "transcript_final", "text": "server-only message"}, ""),
    ({"no_type": True}, ""),
])
def test_invalid_client_messages_raise_protocol_error(message, fragment):
    with pytest.raises(p.ProtocolError) as info:
        parse(message)
    assert info.value.code == "invalid_message" and fragment in str(info.value)


def test_error_text_never_echoes_the_token():
    with pytest.raises(p.ProtocolError) as info:
        parse({"type": "hello", "token": "tok-secret", "target_lang": "nope"})
    assert "tok-secret" not in str(info.value)


def test_garbage_and_oversized_text_frames():
    for raw in ("not json", "[]", '"hello"', "42"):
        with pytest.raises(p.ProtocolError):
            p.parse_client_message(raw)
    with pytest.raises(p.ProtocolError) as info:
        p.parse_client_message(json.dumps({"type": "ping", "pad": "x" * p.MAX_TEXT_FRAME_CHARS}))
    assert info.value.code == "message_too_large"


def test_audio_frame_validation():
    p.validate_audio_frame(bytes(1024))
    p.validate_audio_frame(bytes(p.MAX_AUDIO_FRAME_BYTES))
    for frame, code in ((b"", "invalid_audio"), (bytes(1023), "invalid_audio"),
                        (bytes(p.MAX_AUDIO_FRAME_BYTES + 2), "audio_frame_too_large")):
        with pytest.raises(p.ProtocolError) as info:
            p.validate_audio_frame(frame)
        assert info.value.code == code


def test_target_languages_are_the_ten_verified_codes():
    assert p.TARGET_LANGUAGES == (
        "bn-IN", "en-IN", "gu-IN", "hi-IN", "kn-IN", "ml-IN", "mr-IN", "pa-IN", "ta-IN", "te-IN"
    )


def test_server_messages_serialise_with_type_and_without_nulls():
    providers = p.Providers(stt="prisma-v3.0", translation="groq", tts="timbre-v2.5", mock=False)
    ready = json.loads(p.Ready(session_id="s", target_lang="en-IN", providers=providers, server_version="0.1.0").model_dump_json(exclude_none=True))
    assert ready["type"] == "ready" and ready["audio_in_sample_rate"] == 16000 and ready["providers"]["mock"] is False
    final = json.loads(p.TranscriptFinal(session_id="s", message_id="s-1", text="नमस्ते").model_dump_json(exclude_none=True))
    assert final == {"type": "transcript_final", "session_id": "s", "message_id": "s-1", "text": "नमस्ते"}
    chunk = json.loads(p.AudioChunk(session_id="s", message_id="s-1", seq=0, byte_length=4800).model_dump_json())
    assert chunk == {"type": "audio_chunk", "session_id": "s", "message_id": "s-1", "seq": 0, "byte_length": 4800}
    with pytest.raises(ValueError):
        p.AudioChunk(session_id="s", message_id="m", seq=0, byte_length=0)


def test_session_ids_message_ids_and_counters():
    sessions = SessionManager(max_sessions=2)
    a, b = sessions.create("en-IN", "0.1.0"), sessions.create("kn-IN")
    assert a.session_id != b.session_id and len(a.session_id) == 32
    assert [a.next_message_id(), a.next_message_id()] == [f"{a.session_id[:8]}-1", f"{a.session_id[:8]}-2"]
    assert b.next_message_id() == f"{b.session_id[:8]}-1"
    a.record_audio_in(32_000)
    assert (a.audio_frames_in, a.audio_seconds_in) == (1, 1.0)
    with pytest.raises(TooManySessionsError):
        sessions.create("en-IN")
    sessions.remove(a.session_id)
    assert sessions.get(a.session_id) is None and sessions.active_count == 1
    sessions.create("en-IN")

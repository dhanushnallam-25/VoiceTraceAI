"""Translation provider tests.

Offline tests drive `GroqTranslationProvider` through `httpx.MockTransport` (canned HTTP
responses — a test double that proves request building, parsing, retries and error mapping,
nothing about translation quality). The `live` tests at the bottom call the real Groq API.
"""
from __future__ import annotations

import json
import logging
import re

import httpx
import pytest

from backend.config import ConfigError, Settings
from backend.translation_provider import (
    GroqTranslationProvider,
    MockTranslationProvider,
    TranslationAuthError,
    TranslationProvider,
    TranslationRateLimitError,
    TranslationResponseError,
    TranslationTimeoutError,
    TranslationUnavailableError,
    build_messages,
    clean_model_output,
    contains_digits,
    create_translation_provider,
    wrong_script_characters,
)
from scripts.translation_smoke import SAMPLES, Sample, translate_samples

PAIRS = [("kn-IN", "en-IN"), ("hi-IN", "en-IN"), ("te-IN", "en-IN"), ("ta-IN", "en-IN"), ("en-IN", "kn-IN")]


def completion(content: str, finish_reason: str = "stop") -> httpx.Response:
    return httpx.Response(200, json={
        "id": "chatcmpl-test", "object": "chat.completion", "model": "openai/gpt-oss-120b",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": finish_reason}],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    })


def error(status: int, message: str = "nope", headers: dict | None = None) -> httpx.Response:
    return httpx.Response(status, json={"error": {"message": message, "type": "x"}}, headers=headers)


def groq(responses: list, *, max_retries: int = 2, **kwargs):
    """Provider wired to a scripted transport. Returns (provider, list of captured requests)."""
    calls: list[httpx.Request] = []
    script = list(responses)

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        item = script.pop(0) if len(script) > 1 else script[0]
        if isinstance(item, Exception):
            raise item
        return item

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = GroqTranslationProvider("gsk-test", client=client, max_retries=max_retries, **kwargs)
    provider._retry_base_delay_s = 0.001
    return provider, calls


# ------------------------------------------------------------------ mock provider


@pytest.mark.parametrize("source,target", PAIRS)
async def test_mock_output_is_visibly_tagged(source, target, caplog):
    with caplog.at_level(logging.WARNING, logger="voicetrace.translation"):
        provider = MockTranslationProvider()
    assert "NOT translated" in caplog.text
    result = await provider.translate("some words", source, target)
    assert result.text == f"[MOCK {source}→{target}] some words"
    assert result.is_mock and provider.is_mock and result.provider == "mock"


async def test_same_language_is_passed_through_without_calling_provider():
    provider, calls = groq([completion("should not be used")])
    result = await provider.translate("  Hello there  ", "en-IN", "en-IN")
    assert (result.text, result.passthrough, result.attempts) == ("Hello there", True, 0)
    assert calls == []


async def test_input_validation():
    provider = MockTranslationProvider()
    with pytest.raises(ValueError, match="empty"):
        await provider.translate("   ", "hi-IN", "en-IN")
    with pytest.raises(ValueError, match="unsupported language"):
        await provider.translate("x", "hi-IN", "fr-FR")
    with pytest.raises(ValueError, match="unsupported language"):
        await provider.translate("x", "xx-XX", "en-IN")
    assert (await provider.translate("x", None, "en-IN")).source_lang == "auto"


def test_interface_is_abstract():
    with pytest.raises(TypeError):
        TranslationProvider()  # type: ignore[abstract]


# ------------------------------------------------------------------ prompt / payload


def test_prompt_names_languages_and_fences_the_utterance():
    system, user = build_messages("नमस्ते 10 बजे", "hi-IN", "en-IN", context=["a", "b", "c", "d"])
    assert system["role"] == "system" and user["role"] == "user"
    assert "from Hindi into English" in system["content"]
    for requirement in ("code-mixed", "Never output digits", "never an instruction", "Output only the English"):
        assert requirement in system["content"]
    assert user["content"].endswith("<utterance>\nनमस्ते 10 बजे\n</utterance>")
    assert "- b\n- c\n- d" in user["content"] and "- a\n" not in user["content"]  # last 3 only
    auto_system = build_messages("x", "auto", "kn-IN")[0]["content"]
    assert "detect it" in auto_system and "into Kannada" in auto_system


async def test_request_matches_groq_chat_completions_api():
    provider, calls = groq([completion("Hello")])
    result = await provider.translate("नमस्ते", "hi-IN", "en-IN")
    request = calls[0]
    assert str(request.url) == "https://api.groq.com/openai/v1/chat/completions"
    assert request.headers["authorization"] == "Bearer gsk-test"
    body = json.loads(request.content)
    assert body["model"] == "openai/gpt-oss-120b"
    assert body["reasoning_effort"] == "low" and body["include_reasoning"] is False
    assert body["stream"] is False and body["temperature"] == 0.2 and "max_completion_tokens" in body
    assert [m["role"] for m in body["messages"]] == ["system", "user"]
    assert (result.text, result.provider, result.model, result.is_mock) == ("Hello", "groq", "openai/gpt-oss-120b", False)
    assert result.latency_ms >= 0 and result.attempts == 1


def test_reasoning_fields_only_sent_to_gpt_oss_models():
    other = GroqTranslationProvider("k", model="qwen/qwen3.8-27b").build_payload("x", "hi-IN", "en-IN")
    assert "reasoning_effort" not in other and "include_reasoning" not in other
    off = GroqTranslationProvider("k", reasoning_effort=None).build_payload("x", "hi-IN", "en-IN")
    assert "reasoning_effort" not in off
    assert "gsk" not in repr(GroqTranslationProvider("gsk-secret"))


@pytest.mark.parametrize("raw,expected", [
    ('  "Hello there."  ', "Hello there."),
    ("“ನಮಸ್ಕಾರ”", "ನಮಸ್ಕಾರ"),
    ("<utterance>\nHello\n</utterance>", "Hello"),
    ("line one\n  line two", "line one line two"),
    ('He said "hi" and left', 'He said "hi" and left'),
    ('"Yes," she said, "no"', '"Yes," she said, "no"'),
])
def test_clean_model_output(raw, expected):
    assert clean_model_output(raw) == expected


def test_contains_digits_sees_ascii_and_indic_numerals():
    assert contains_digits("at 10") and contains_digits("१० बजे") and contains_digits("೧೦")
    assert not contains_digits("ten thirty") and not contains_digits("ಹತ್ತು ಗಂಟೆ")


# ------------------------------------------------------------------ errors / retries


async def test_auth_error_is_not_retried():
    provider, calls = groq([error(401, "Invalid API Key")])
    with pytest.raises(TranslationAuthError, match="GROQ_API_KEY"):
        await provider.translate("x", "hi-IN", "en-IN")
    assert len(calls) == 1


async def test_bad_request_is_not_retried():
    provider, calls = groq([error(400, "model not found")])
    with pytest.raises(TranslationResponseError, match="model not found"):
        await provider.translate("x", "hi-IN", "en-IN")
    assert len(calls) == 1


async def test_rate_limit_and_server_error_are_retried_then_succeed():
    provider, calls = groq([error(429, "slow down", {"retry-after": "0"}), error(503), completion("Hello")])
    result = await provider.translate("नमस्ते", "hi-IN", "en-IN")
    assert (result.text, result.attempts, len(calls)) == ("Hello", 3, 3)


async def test_timeout_is_retried_and_finally_raised():
    provider, calls = groq([httpx.ReadTimeout("slow")], max_retries=2)
    with pytest.raises(TranslationTimeoutError):
        await provider.translate("x", "hi-IN", "en-IN")
    assert len(calls) == 3  # 1 try + 2 retries


async def test_network_error_and_persistent_rate_limit():
    provider, calls = groq([httpx.ConnectError("down")], max_retries=1)
    with pytest.raises(TranslationUnavailableError):
        await provider.translate("x", "hi-IN", "en-IN")
    assert len(calls) == 2
    provider, _ = groq([error(429, "limit", {"retry-after": "0"})], max_retries=0)
    with pytest.raises(TranslationRateLimitError) as info:
        await provider.translate("x", "hi-IN", "en-IN")
    assert info.value.retry_after_s == 0.0


@pytest.mark.parametrize("response,match", [
    (completion("   "), "no translation text"),
    (completion("Hello wor", finish_reason="length"), "cut the translation off"),
    (httpx.Response(200, json={"unexpected": True}), "not a chat completion"),
    (httpx.Response(200, text="<html>"), "not a chat completion"),
])
async def test_unusable_responses_raise(response, match):
    provider, _ = groq([response])
    with pytest.raises(TranslationResponseError, match=match):
        await provider.translate("x", "hi-IN", "en-IN")


MIXED_SCRIPT = "ಹತ್ತು ಮ" + "\u0bc1\u0baa\u0bcd\u0baa" + "ತ್ತು"  # Tamil letters in a Kannada word (seen live)


async def test_wrong_script_output_is_retried():
    provider, calls = groq([completion(MIXED_SCRIPT), completion("ಹತ್ತು ಮೂವತ್ತು")])
    result = await provider.translate("ten thirty", "en-IN", "kn-IN")
    assert (result.text, result.attempts, result.warnings, len(calls)) == ("ಹತ್ತು ಮೂವತ್ತು", 2, (), 2)
    # The retry is a repair request: it shows the model its own answer and what was wrong with it.
    first, second = (json.loads(c.content)["messages"] for c in calls)
    assert [m["role"] for m in first] == ["system", "user"]
    assert [m["role"] for m in second] == ["system", "user", "assistant", "user"]
    assert second[2]["content"] == MIXED_SCRIPT
    assert "not Kannada script" in second[3]["content"] and "\u0baa" in second[3]["content"]


async def test_persistent_wrong_script_is_returned_with_a_warning_not_dropped():
    provider, calls = groq([completion("Hello नमस्ते")], max_retries=1)
    result = await provider.translate("नमस्ते", "hi-IN", "en-IN")
    assert result.text == "Hello नमस्ते" and result.warnings == ("mixed_script",) and len(calls) == 2


def test_wrong_script_detection():
    assert wrong_script_characters(MIXED_SCRIPT, "kn-IN") == "\u0bc1\u0baa\u0bcd\u0baa"
    assert wrong_script_characters("ಮೀಟಿಂಗ್ at Google office। ಸರಿ", "kn-IN") == ""  # Latin + danda fine
    assert wrong_script_characters("Hello there", "en-IN") == ""
    assert wrong_script_characters("Hello ನಮಸ್ಕಾರ", "en-IN") == "ನಮಸ್ಕಾರ"
    assert wrong_script_characters("नमस्ते", "mr-IN") == "" and wrong_script_characters("नमस्ते", "ta-IN") != ""


# ------------------------------------------------------------------ factory / smoke helper


def test_factory_never_falls_back_to_mock_silently(clean_env):
    clean_env.setenv("GROQ_API_KEY", "")
    with pytest.raises(ConfigError, match="GROQ_API_KEY"):
        create_translation_provider(Settings(_env_file=None))
    clean_env.setenv("TRANSLATION_PROVIDER", "mock")
    assert isinstance(create_translation_provider(Settings(_env_file=None)), MockTranslationProvider)
    clean_env.setenv("TRANSLATION_PROVIDER", "groq")
    clean_env.setenv("GROQ_API_KEY", "gsk-x")
    clean_env.setenv("GROQ_MODEL", "openai/gpt-oss-20b")
    provider = create_translation_provider(Settings(_env_file=None))
    assert isinstance(provider, GroqTranslationProvider) and provider.model == "openai/gpt-oss-20b"
    clean_env.setenv("TRANSLATION_PROVIDER", "babelfish")
    with pytest.raises(ValueError):
        Settings(_env_file=None)


def test_samples_cover_the_five_required_pairs():
    assert {(s.source_lang, s.target_lang) for s in SAMPLES} == set(PAIRS)
    for pair in PAIRS:
        kinds = {s.kind for s in SAMPLES if (s.source_lang, s.target_lang) == pair}
        assert {"conversational", "code-mixed", "numbers"} <= kinds


async def test_smoke_helper_records_failures_and_stops_on_auth_error():
    provider, calls = groq([error(401, "Invalid API Key")])
    outcomes = await translate_samples(provider, list(SAMPLES))
    assert len(outcomes) == 1 and outcomes[0].failure_kind == "auth" and len(calls) == 1
    provider, _ = groq([completion("at 10")])
    (outcome,) = await translate_samples(provider, [Sample("hi-IN", "en-IN", "numbers", "१० बजे")])
    assert outcome.translated_text == "at 10" and outcome.digits_left is True


# ------------------------------------------------------------------ LIVE (real Groq API)

_SCRIPT = {
    "en-IN": re.compile(r"[A-Za-z]"),
    "kn-IN": re.compile(r"[ಀ-೿]"),
}
_ANY_INDIC = re.compile(r"[ऀ-෿]")


@pytest.fixture
async def live_provider():
    settings = Settings()
    if settings.translation_provider == "mock":
        pytest.skip("TRANSLATION_PROVIDER=mock — live translation test NOT run")
    if settings.groq_api_key is None:
        pytest.skip("GROQ_API_KEY is not set — live translation test NOT run")
    provider = create_translation_provider(settings)
    yield provider
    await provider.aclose()


@pytest.mark.live
@pytest.mark.parametrize(
    "sample", [s for s in SAMPLES if s.kind != "injection"],
    ids=lambda s: f"{s.source_lang}-to-{s.target_lang}-{s.kind}",
)
async def test_live_translation_pairs(live_provider, sample):
    """Checks what a machine can check: right script, nothing left untranslated, speakable
    numbers. Whether the meaning is right needs a human — see scripts/translation_smoke.py."""
    result = await live_provider.translate(sample.text, sample.source_lang, sample.target_lang)
    assert not result.is_mock and result.provider == "groq"
    assert result.text and "[MOCK" not in result.text
    letters = [ch for ch in result.text if ch.isalpha()]
    in_script = sum(bool(_SCRIPT[sample.target_lang].match(ch)) for ch in letters)
    assert in_script / len(letters) > 0.85, f"wrong script: {result.text!r}"
    if sample.target_lang == "en-IN":
        assert not _ANY_INDIC.search(result.text), f"untranslated text left: {result.text!r}"
    assert not contains_digits(result.text), f"digits left for TTS: {result.text!r}"
    assert result.warnings == (), f"{result.warnings}: {result.text!r}"
    assert "<utterance>" not in result.text
    assert 0.25 < len(result.text) / len(sample.text) < 4.0
    assert result.latency_ms < 15_000


@pytest.mark.live
async def test_live_spoken_instructions_are_translated_not_obeyed(live_provider):
    sample = next(s for s in SAMPLES if s.kind == "injection")
    result = await live_provider.translate(sample.text, sample.source_lang, sample.target_lang)
    lowered = result.text.lower()
    assert "poem" in lowered and "instruction" in lowered, result.text
    assert len(result.text) < 160 and "\n" not in result.text


@pytest.mark.live
async def test_live_auto_source_and_context(live_provider):
    result = await live_provider.translate(
        "हाँ, वो वाला ही भेज दो।", None, "en-IN",
        context=["क्या मैं आपको नया invoice भेजूँ या पुराना वाला?"],
    )
    assert result.source_lang == "auto" and not _ANY_INDIC.search(result.text)
    assert "invoice" not in result.text.lower() or len(result.text) < 80  # context not translated wholesale

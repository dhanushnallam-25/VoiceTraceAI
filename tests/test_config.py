from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from backend.config import ConfigError, Settings, get_settings, validate_prisma_language_code


def make(**env: str) -> Settings:
    return Settings(_env_file=None, **env)  # type: ignore[call-arg]


def test_defaults_match_documented_endpoint(clean_env):
    s = make()
    assert s.prisma_ws_url == "wss://api.vachana.ai/stt/v3/stream"
    assert s.prisma_model == "prisma-v3.0"
    assert s.prisma_language_code == "indic-auto"
    assert s.host == "127.0.0.1"


def test_missing_key_error_names_the_variable(clean_env):
    s = make()
    assert s.missing_credentials() == ["GNANI_API_KEY", "GROQ_API_KEY"]
    clean_env.setenv("TRANSLATION_PROVIDER", "mock")
    assert make().missing_credentials() == ["GNANI_API_KEY"]
    with pytest.raises(ConfigError, match="GNANI_API_KEY"):
        s.require_gnani_api_key()


def test_blank_key_counts_as_missing(clean_env):
    clean_env.setenv("GNANI_API_KEY", "   ")
    assert make().gnani_api_key is None


def test_key_is_read_from_env_and_never_in_repr(clean_env):
    clean_env.setenv("GNANI_API_KEY", "super-secret-value")
    s = make()
    assert s.require_gnani_api_key() == "super-secret-value"
    assert "super-secret-value" not in repr(s)
    assert "super-secret-value" not in s.model_dump_json()


@pytest.mark.parametrize("value", ["indic-auto", "kn-IN", "hi-IN,en-IN", "hi-IN, en-IN ,ta-IN,te-IN"])
def test_language_code_accepts_documented_forms(value):
    assert validate_prisma_language_code(value)


@pytest.mark.parametrize("value", ["", "kn", "as-IN", "hi-IN,en-IN,ta-IN,te-IN,kn-IN", "auto"])
def test_language_code_rejects_everything_else(value):
    with pytest.raises(ValueError):
        validate_prisma_language_code(value)


def test_invalid_env_values_fail_fast(clean_env):
    clean_env.setenv("PRISMA_FORMAT", "fancy")
    with pytest.raises(ValidationError):
        make()


def test_health_reports_missing_credentials_without_leaking(clean_env):
    from backend.main import app

    clean_env.setenv("GNANI_API_KEY", "super-secret-value")
    clean_env.setenv("GROQ_API_KEY", "")  # override whatever the developer's .env holds
    clean_env.setenv("VOICETRACE_CLIENT_TOKEN", "")
    clean_env.setenv("TRANSLATION_PROVIDER", "groq")
    get_settings.cache_clear()
    try:
        with TestClient(app) as client:
            response = client.get("/health")
    finally:
        get_settings.cache_clear()
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["credentials"] == {"gnani_api_key": True, "groq_api_key": False, "client_token": False}
    assert body["protocol_version"] == 1 and body["active_sessions"] == 0
    assert body["pipeline"] == "transport_only"  # GROQ_API_KEY is missing, so no speech pipeline
    assert body["translation"] == {"provider": "groq", "is_mock": False}
    assert "super-secret-value" not in response.text

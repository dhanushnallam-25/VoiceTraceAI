"""Application settings, loaded from environment variables / `.env`.

Secrets are `SecretStr` so they never appear in logs or reprs. Nothing here is ever sent to the
browser extension.
"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# Language codes copied from https://docs.gnani.ai/api/STT/models/prisma-v3 ("Supported languages").
# These are the codes Prisma v3.0 accepts in `language_code` and returns in
# `detected_language_code`. Timbre (TTS) codes are verified separately in Milestone 3.
PRISMA_LANGUAGES: dict[str, str] = {
    "bn-IN": "Bengali",
    "en-IN": "English",
    "gu-IN": "Gujarati",
    "hi-IN": "Hindi",
    "kn-IN": "Kannada",
    "ml-IN": "Malayalam",
    "mr-IN": "Marathi",
    "pa-IN": "Punjabi",
    "ta-IN": "Tamil",
    "te-IN": "Telugu",
}
PRISMA_AUTO_LANGUAGE = "indic-auto"
PRISMA_FORMATS = ("verbatim", "transcribe", "codemix", "transliterate")
PRISMA_SAMPLE_RATES = (8000, 16000, 44100, 48000)

# --- Timbre (TTS) ------------------------------------------------------------
# From https://docs.gnani.ai/api/TTS/tts-websocket ("Request Parameters" → language).
TIMBRE_LANGUAGES: dict[str, str] = {
    "hi-IN": "Hindi",
    "en-IN": "English",
    "ta-IN": "Tamil",
    "te-IN": "Telugu",
    "kn-IN": "Kannada",
    "ml-IN": "Malayalam",
    "mr-IN": "Marathi",
    "pa-IN": "Punjabi",
    "bn-IN": "Bengali",
    "gu-IN": "Gujarati",
    "hi-en": "Hinglish",
}
TIMBRE_AUTO_LANGUAGE = "auto"
TIMBRE_SAMPLE_RATES = (8000, 16000, 22050, 24000, 44100, 48000)
TIMBRE_MODELS = ("timbre-v2.5", "timbre-v3.0")
# "Preferred voices by language" for timbre-v2.5, copied from
# https://docs.gnani.ai/api/TTS/available-voices (2026-11-15). First entry is our default.
TIMBRE_V25_VOICES: dict[str, tuple[str, ...]] = {
    "en-IN": ("Kaveri", "Trupti", "Devika", "Pranav", "Shlok", "Girish"),
    "hi-IN": ("Nalini", "Bhavna", "Yashvi", "Urmila", "Jwala", "Chitra", "Ambuja", "Deepak",
              "Roopesh", "Vikrant", "Hemraj", "Jalaj", "Omkar"),
    "hi-en": ("Poorvi",),
    "ta-IN": ("Asmita", "Trisha", "Brinda", "Vedika", "Noopur"),
    "te-IN": ("Suhana", "Lehara", "Lavanya", "Yukti", "Varuni"),
    "kn-IN": ("Saanvi", "Kavin"),
    "ml-IN": ("Reshma", "Riyaan"),
    "mr-IN": ("Zahira", "Ishaan"),
    "bn-IN": ("Kirra", "Dhruva"),
    "gu-IN": ("Falak", "Veera"),
    "pa-IN": ("Mehuli", "Zayan"),
}
TIMBRE_V25_DEFAULT_VOICES: dict[str, str] = {lang: v[0] for lang, v in TIMBRE_V25_VOICES.items()}


class ConfigError(RuntimeError):
    """Raised when required configuration is missing or invalid."""


def validate_prisma_language_code(value: str) -> str:
    """Accept `indic-auto`, one supported code, or a comma-separated list of 1-4 codes."""
    value = value.strip()
    if value == PRISMA_AUTO_LANGUAGE:
        return value
    codes = [c.strip() for c in value.split(",") if c.strip()]
    if not 1 <= len(codes) <= 4:
        raise ValueError("language_code must be 'indic-auto' or 1-4 comma-separated codes")
    unknown = [c for c in codes if c not in PRISMA_LANGUAGES]
    if unknown:
        raise ValueError(
            f"unsupported Prisma language code(s) {unknown}; supported: {sorted(PRISMA_LANGUAGES)}"
        )
    return ",".join(codes)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Gnani
    gnani_api_key: SecretStr | None = Field(default=None, alias="GNANI_API_KEY")
    prisma_ws_url: str = Field(default="wss://api.vachana.ai/stt/v3/stream", alias="PRISMA_WS_URL")
    prisma_model: str = Field(default="prisma-v3.0", alias="PRISMA_MODEL")
    prisma_language_code: str = Field(default=PRISMA_AUTO_LANGUAGE, alias="PRISMA_LANGUAGE_CODE")
    prisma_format: str = Field(default="verbatim", alias="PRISMA_FORMAT")
    prisma_min_silence_ms: int = Field(
        default=700, ge=100, le=2000, alias="PRISMA_MIN_SILENCE_MS"
    )
    # Force a transcript at least this often during non-stop speech (docs: x-max-speech-s, 5-120).
    prisma_max_speech_s: float = Field(default=10.0, ge=5.0, le=120.0, alias="PRISMA_MAX_SPEECH_S")
    # Keep the STT session open through long silences (docs: x-idle-timeout-sec, 5-900).
    prisma_idle_timeout_s: int = Field(default=900, ge=5, le=900, alias="PRISMA_IDLE_TIMEOUT_S")
    prisma_connect_timeout_s: float = Field(
        default=10.0, gt=0, le=60, alias="PRISMA_CONNECT_TIMEOUT_S"
    )

    # Timbre TTS
    timbre_ws_url: str = Field(default="wss://api.vachana.ai/api/v1/tts", alias="TIMBRE_WS_URL")
    timbre_model: str = Field(default="timbre-v2.5", alias="TIMBRE_MODEL")
    timbre_sample_rate: int = Field(default=24000, alias="TIMBRE_SAMPLE_RATE")
    timbre_speed: float = Field(default=1.0, ge=0.85, le=1.15, alias="TIMBRE_SPEED")
    # Optional per-language voice overrides as JSON, e.g. {"kn-IN": "Kavin"}
    timbre_voices: dict[str, str] = Field(default_factory=dict, alias="TIMBRE_VOICES")

    # Translation
    translation_provider: str = Field(default="groq", alias="TRANSLATION_PROVIDER")
    translation_timeout_s: float = Field(default=8.0, gt=0, le=60, alias="TRANSLATION_TIMEOUT_S")
    translation_max_retries: int = Field(default=2, ge=0, le=5, alias="TRANSLATION_MAX_RETRIES")
    groq_api_key: SecretStr | None = Field(default=None, alias="GROQ_API_KEY")
    groq_model: str = Field(default="openai/gpt-oss-120b", alias="GROQ_MODEL")
    groq_base_url: str = Field(default="https://api.groq.com/openai/v1", alias="GROQ_BASE_URL")
    # low | medium | high for openai/gpt-oss-* models; empty to omit the parameter
    groq_reasoning_effort: str = Field(default="low", alias="GROQ_REASONING_EFFORT")

    # Pipeline
    # Speak utterances that are already in the listener's language? Default: subtitle only.
    speak_passthrough: bool = Field(default=False, alias="VOICETRACE_SPEAK_PASSTHROUGH")

    # Local backend
    host: str = Field(default="127.0.0.1", alias="VOICETRACE_HOST")
    port: int = Field(default=8765, ge=1, le=65535, alias="VOICETRACE_PORT")
    client_token: SecretStr | None = Field(default=None, alias="VOICETRACE_CLIENT_TOKEN")
    # JSON list of exact Origins allowed on /ws, e.g. ["chrome-extension://abcdefgh..."].
    # Empty = any chrome-extension:// origin. Web page origins are always refused.
    allowed_origins: list[str] = Field(default_factory=list, alias="VOICETRACE_ALLOWED_ORIGINS")
    hello_timeout_s: float = Field(default=5.0, gt=0, le=60, alias="VOICETRACE_HELLO_TIMEOUT_S")
    max_sessions: int = Field(default=4, ge=1, le=64, alias="VOICETRACE_MAX_SESSIONS")
    log_level: str = Field(default="INFO", alias="LOG_LEVEL")

    @field_validator("gnani_api_key", "client_token", "groq_api_key", mode="before")
    @classmethod
    def _blank_secret_is_missing(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("prisma_language_code")
    @classmethod
    def _check_language(cls, value: str) -> str:
        return validate_prisma_language_code(value)

    @field_validator("prisma_format")
    @classmethod
    def _check_format(cls, value: str) -> str:
        if value not in PRISMA_FORMATS:
            raise ValueError(f"PRISMA_FORMAT must be one of {PRISMA_FORMATS}")
        return value

    @field_validator("timbre_model")
    @classmethod
    def _check_timbre_model(cls, value: str) -> str:
        if value not in TIMBRE_MODELS:
            raise ValueError(f"TIMBRE_MODEL must be one of {TIMBRE_MODELS}")
        return value

    @field_validator("timbre_sample_rate")
    @classmethod
    def _check_timbre_rate(cls, value: int) -> int:
        if value not in TIMBRE_SAMPLE_RATES:
            raise ValueError(f"TIMBRE_SAMPLE_RATE must be one of {TIMBRE_SAMPLE_RATES}")
        return value

    @field_validator("translation_provider")
    @classmethod
    def _check_translation_provider(cls, value: str) -> str:
        value = value.strip().lower()
        if value not in ("groq", "mock"):
            raise ValueError("TRANSLATION_PROVIDER must be 'groq' or 'mock'")
        return value

    def require_gnani_api_key(self) -> str:
        """Return the Gnani key or fail with a message that names the variable."""
        if self.gnani_api_key is None:
            raise ConfigError(
                "GNANI_API_KEY is not set. Add it to the .env file in the project root "
                "(see .env.example) or export it as an environment variable."
            )
        return self.gnani_api_key.get_secret_value()

    def missing_credentials(self) -> list[str]:
        missing: list[str] = []
        if self.gnani_api_key is None:
            missing.append("GNANI_API_KEY")
        if self.translation_provider == "groq" and self.groq_api_key is None:
            missing.append("GROQ_API_KEY")
        return missing


@lru_cache
def get_settings() -> Settings:
    return Settings()

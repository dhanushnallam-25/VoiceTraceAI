"""FastAPI entry point. Routing only — no business logic here."""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI, WebSocket

from backend import __version__
from backend import protocol
from backend.config import ConfigError, get_settings
from backend.pipeline import TransportOnlyPipeline, create_speech_pipeline_factory
from backend.session_manager import SessionManager
from backend.websocket_manager import handle_connection

logger = logging.getLogger("voicetrace")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    logging.basicConfig(
        level=settings.log_level.upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    missing = settings.missing_credentials()
    if missing:
        logger.warning("Missing credentials: %s - live API calls will fail.", ", ".join(missing))
    if settings.client_token is None:
        logger.warning(
            "VOICETRACE_CLIENT_TOKEN is not set - every /ws connection will be refused. "
            "Run `python -m scripts.generate_client_token`."
        )
    # Tests install their own factory on app.state before startup; only fill in the default.
    translator = None
    installed = app.state.pipeline_factory is None
    if installed:
        try:
            app.state.pipeline_factory, translator = create_speech_pipeline_factory(settings)
            logger.info(
                "speech pipeline ready: stt=%s translation=%s%s tts=%s",
                settings.prisma_model, translator.name, " (MOCK)" if translator.is_mock else "",
                settings.timbre_model,
            )
        except (ConfigError, ValueError) as exc:
            app.state.pipeline_factory = TransportOnlyPipeline
            logger.warning("speech pipeline NOT started (%s). /ws will accept audio but not process it.", exc)
    try:
        yield
    finally:
        if translator is not None:
            await translator.aclose()
        if installed:
            app.state.pipeline_factory = None


app = FastAPI(title="VoiceTrace AI backend", version=__version__, lifespan=lifespan)
# Tests replace these on app.state. The pipeline factory is chosen at startup (see lifespan).
app.state.sessions = SessionManager(max_sessions=get_settings().max_sessions)
app.state.pipeline_factory = None


@app.get("/health")
async def health() -> dict[str, object]:
    """Liveness + configuration summary. Reports only whether secrets are set, never values."""
    settings = get_settings()
    return {
        "status": "ok",
        "version": __version__,
        "protocol_version": protocol.PROTOCOL_VERSION,
        "active_sessions": app.state.sessions.active_count,
        "pipeline": "transport_only" if app.state.pipeline_factory is TransportOnlyPipeline else "speech",
        "credentials": {
            "gnani_api_key": settings.gnani_api_key is not None,
            "groq_api_key": settings.groq_api_key is not None,
            "client_token": settings.client_token is not None,
        },
        "translation": {
            "provider": settings.translation_provider,
            "is_mock": settings.translation_provider == "mock",
        },
        "missing_credentials": settings.missing_credentials(),
        "prisma": {
            "model": settings.prisma_model,
            "language_code": settings.prisma_language_code,
            "format": settings.prisma_format,
        },
    }


@app.websocket("/ws")
async def ws_endpoint(websocket: WebSocket) -> None:
    await handle_connection(
        websocket,
        settings=get_settings(),
        sessions=app.state.sessions,
        pipeline_factory=app.state.pipeline_factory,
    )

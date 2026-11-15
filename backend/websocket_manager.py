"""Lifecycle of one extension connection on `/ws`: origin check → `hello`/token → session →
receive loop → teardown. Message shapes live in protocol.py; this module only enforces order,
authentication and limits, and hands audio to the session's pipeline.
"""
from __future__ import annotations

import asyncio
import hmac
import logging
from typing import Sequence

from starlette.websockets import WebSocket, WebSocketDisconnect

from backend import __version__
from backend import protocol as p
from backend.audio_stream import ChannelClosed, ClientChannel
from backend.config import Settings
from backend.pipeline import PipelineFactory, SessionPipeline
from backend.session_manager import Session, SessionManager, TooManySessionsError

logger = logging.getLogger("voicetrace.ws")

MAX_PROTOCOL_ERRORS = 5  # a client that keeps sending junk is disconnected


def origin_allowed(origin: str | None, allowed: Sequence[str]) -> bool:
    """Decide whether a WebSocket `Origin` may connect.

    * No Origin header: a non-browser client (tests, scripts). Allowed — it still needs the token.
    * Allow-list configured (VOICETRACE_ALLOWED_ORIGINS): exact match only.
    * No allow-list: any `chrome-extension://` origin. Web pages (`http://`, `https://`) are
      always refused, so a site open in the browser cannot talk to the local backend.
    """
    if origin is None:
        return True
    if allowed:
        return origin in allowed
    return origin.startswith("chrome-extension://")


async def _receive(ws: WebSocket) -> str | bytes | None:
    """One inbound frame: str (text), bytes (binary) or None when the client disconnected."""
    message = await ws.receive()
    if message["type"] == "websocket.disconnect":
        return None
    if message.get("bytes") is not None:
        return message["bytes"]
    return message.get("text") or ""


async def _refuse(ws: WebSocket, close_code: int, error_code: str, message: str) -> None:
    """Tell the client why (before a session exists) and close."""
    try:
        await ws.send_text(p.Error(code=error_code, message=message).model_dump_json(exclude_none=True))
        await ws.close(code=close_code, reason=error_code)
    except Exception:  # the peer may already be gone
        pass


async def _handshake(ws: WebSocket, settings: Settings) -> p.Hello | None:
    """Wait for a valid `hello` carrying the right token. Returns None after refusing."""
    try:
        frame = await asyncio.wait_for(_receive(ws), timeout=settings.hello_timeout_s)
    except TimeoutError:
        await _refuse(ws, p.CLOSE_HELLO_TIMEOUT, "hello_timeout", "no hello message received in time")
        return None
    if frame is None:
        return None
    if isinstance(frame, bytes):
        await _refuse(ws, p.CLOSE_PROTOCOL_ERROR, "hello_required", "the first frame must be a hello message")
        return None
    try:
        message = p.parse_client_message(frame)
    except p.ProtocolError as exc:
        await _refuse(ws, p.CLOSE_PROTOCOL_ERROR, exc.code, str(exc))
        return None
    if not isinstance(message, p.Hello):
        await _refuse(ws, p.CLOSE_PROTOCOL_ERROR, "hello_required", "the first frame must be a hello message")
        return None

    expected = settings.client_token
    if expected is None:
        logger.error("VOICETRACE_CLIENT_TOKEN is not set; refusing all /ws connections")
        await _refuse(
            ws, p.CLOSE_UNAUTHORIZED, "server_token_not_configured",
            "the backend has no VOICETRACE_CLIENT_TOKEN configured; run "
            "`python -m scripts.generate_client_token` and restart it",
        )
        return None
    if not hmac.compare_digest(message.token.encode(), expected.get_secret_value().encode()):
        logger.warning("rejected /ws connection: wrong client token")
        await _refuse(ws, p.CLOSE_UNAUTHORIZED, "unauthorized", "invalid client token")
        return None
    return message


async def handle_connection(
    ws: WebSocket,
    *,
    settings: Settings,
    sessions: SessionManager,
    pipeline_factory: PipelineFactory,
) -> None:
    origin = ws.headers.get("origin")
    if not origin_allowed(origin, settings.allowed_origins):
        logger.warning("rejected /ws connection from origin %r", origin)
        await ws.close(code=1008)  # before accept → the client sees HTTP 403
        return
    await ws.accept()

    hello = await _handshake(ws, settings)
    if hello is None:
        return

    try:
        session = sessions.create(hello.target_lang, hello.client_version)
    except TooManySessionsError as exc:
        await _refuse(ws, p.CLOSE_TOO_MANY_SESSIONS, "too_many_sessions", str(exc))
        return

    channel = ClientChannel(ws, session)
    pipeline: SessionPipeline | None = None
    close_code: int | None = None
    logger.info(
        "session %s opened target_lang=%s client=%s", session.session_id, session.target_lang, session.client_version
    )
    try:
        pipeline = pipeline_factory(session)
        await channel.send(p.Ready(
            session_id=session.session_id, target_lang=session.target_lang,
            providers=pipeline.providers, server_version=__version__,
        ))
        await pipeline.start(channel)
        close_code = await _receive_loop(ws, channel, session, pipeline)
    except (ChannelClosed, WebSocketDisconnect):
        pass
    except Exception:
        logger.exception("session %s crashed", session.session_id)
        close_code = p.CLOSE_INTERNAL_ERROR
        try:
            await channel.send_error("internal_error", "the backend hit an unexpected error", retryable=True)
        except ChannelClosed:
            pass
    finally:
        channel.mark_closed()
        if pipeline is not None:
            try:
                await pipeline.stop()
            except Exception:
                logger.exception("pipeline.stop() failed for session %s", session.session_id)
        sessions.remove(session.session_id)
        logger.info(
            "session %s closed audio_in=%.1fs frames=%d messages=%d audio_out_bytes=%d age=%.1fs",
            session.session_id, session.audio_seconds_in, session.audio_frames_in,
            session.messages_started, session.audio_bytes_out, session.age_s,
        )
        if close_code is not None:
            try:
                await ws.close(code=close_code)
            except Exception:
                pass


async def _receive_loop(
    ws: WebSocket, channel: ClientChannel, session: Session, pipeline: SessionPipeline
) -> int | None:
    """Run until the client leaves. Returns the close code to send, or None if already gone."""
    protocol_errors = 0
    while True:
        frame = await _receive(ws)
        if frame is None:
            return None
        try:
            if isinstance(frame, bytes):
                p.validate_audio_frame(frame)
                session.record_audio_in(len(frame))
                try:
                    await pipeline.feed_audio(frame)
                except ChannelClosed:
                    raise
                except Exception:
                    logger.exception("pipeline.feed_audio failed for session %s", session.session_id)
                    await channel.send_error(
                        "pipeline_error", "audio could not be processed", retryable=True
                    )
                continue

            message = p.parse_client_message(frame)
            if isinstance(message, p.Ping):
                await channel.send(p.Pong(t=message.t))
            elif isinstance(message, p.ConfigUpdate):
                session.target_lang = message.target_lang
                await pipeline.set_target_lang(message.target_lang)
                await channel.send_status("config_updated", f"target language is now {message.target_lang}")
            elif isinstance(message, p.Stop):
                return p.CLOSE_NORMAL
            else:  # a second hello
                raise p.ProtocolError("unexpected_hello", "hello was already received for this connection")
        except p.ProtocolError as exc:
            protocol_errors += 1
            await channel.send_error(exc.code, str(exc))
            if protocol_errors >= MAX_PROTOCOL_ERRORS:
                logger.warning("session %s closed after %d protocol errors", session.session_id, protocol_errors)
                return p.CLOSE_PROTOCOL_ERROR

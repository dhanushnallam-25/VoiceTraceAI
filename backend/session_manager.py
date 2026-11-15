"""Session registry: one `Session` per connected extension capture.

Holds identity (session_id, message ids), the user's settings and counters. No audio or transcript
content is stored here — only sizes and counts.
"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field


class TooManySessionsError(RuntimeError):
    pass


@dataclass
class Session:
    session_id: str
    target_lang: str
    client_version: str = "unknown"
    created_at: float = field(default_factory=time.monotonic)
    audio_frames_in: int = 0
    audio_bytes_in: int = 0
    messages_started: int = 0
    audio_bytes_out: int = 0

    def next_message_id(self) -> str:
        """Id for the next utterance: `<first 8 of session id>-<n>`, n starting at 1."""
        self.messages_started += 1
        return f"{self.session_id[:8]}-{self.messages_started}"

    def record_audio_in(self, byte_count: int) -> None:
        self.audio_frames_in += 1
        self.audio_bytes_in += byte_count

    @property
    def audio_seconds_in(self) -> float:
        return self.audio_bytes_in / 2 / 16_000

    @property
    def age_s(self) -> float:
        return time.monotonic() - self.created_at


class SessionManager:
    def __init__(self, max_sessions: int = 4) -> None:
        self._max_sessions = max_sessions
        self._sessions: dict[str, Session] = {}

    def create(self, target_lang: str, client_version: str = "unknown") -> Session:
        if len(self._sessions) >= self._max_sessions:
            raise TooManySessionsError(f"at most {self._max_sessions} sessions may be open at once")
        session = Session(session_id=uuid.uuid4().hex, target_lang=target_lang, client_version=client_version)
        self._sessions[session.session_id] = session
        return session

    def get(self, session_id: str) -> Session | None:
        return self._sessions.get(session_id)

    def remove(self, session_id: str) -> None:
        self._sessions.pop(session_id, None)

    @property
    def active_count(self) -> int:
        return len(self._sessions)

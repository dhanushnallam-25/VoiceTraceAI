"""TEST DOUBLE for the Gnani Timbre realtime TTS socket.

Mirrors the frame sequence observed on the live API on 2026-11-15, including the undocumented
second `complete` frame. The "audio" it returns is `pcm` cut into `chunk_sizes` — it is not
speech and is not evidence that the real API works. Used only by offline tests.
"""
from __future__ import annotations

import asyncio
import base64
import http
import json
from dataclasses import dataclass, field

from websockets.asyncio.server import ServerConnection
from websockets.exceptions import ConnectionClosed

FAKE_KEY = "test-key-not-a-real-credential"


@dataclass
class FakeTimbreServer:
    url: str = ""
    valid_key: str = FAKE_KEY
    pcm: bytes = bytes(range(256)) * 16  # 4,096 bytes
    chunk_sizes: tuple[int, ...] = (512, 1024)
    send_trailing_complete: bool = True
    close_mid_stream: bool = False
    stall_after_start: bool = False
    requests: list[dict] = field(default_factory=list)
    connections: int = 0

    def process_request(self, connection: ServerConnection, request):  # noqa: ANN001
        if request.headers.get("X-API-Key-ID") != self.valid_key:
            return connection.respond(http.HTTPStatus.UNAUTHORIZED, "invalid api key\n")
        return None

    async def _error(self, ws: ServerConnection, message: str) -> None:
        await ws.send(json.dumps({"type": "error", "message": message}))

    async def handler(self, ws: ServerConnection) -> None:
        self.connections += 1
        try:
            async for message in ws:
                request = json.loads(message)
                self.requests.append(request)
                if not request.get("text"):
                    await self._error(ws, "Invalid request: Text is required and cannot be empty")
                    continue
                if request.get("voice") == "Nobody":
                    await self._error(
                        ws, "Invalid request: Voice 'Nobody' is not supported by model 'timbre-v2.5'."
                    )
                    continue
                await ws.send(json.dumps(
                    {"type": "start", "message": "Streaming started", "request_id": "fake-tts"}
                ))
                if self.stall_after_start:
                    await ws.wait_closed()  # send nothing more until the client gives up
                    return
                index, offset = 0, 0
                while offset < len(self.pcm):
                    size = self.chunk_sizes[index % len(self.chunk_sizes)]
                    index += 1
                    chunk = self.pcm[offset : offset + size]
                    offset += size
                    await ws.send(json.dumps({"type": "audio", "data": {
                        "chunk_index": index,
                        "audio": base64.b64encode(chunk).decode(),
                        "is_final": False,
                    }}))
                    if self.close_mid_stream:
                        await ws.close(1011, "boom")
                        return
                await ws.send(json.dumps({"type": "complete", "data": {
                    "chunk_index": index + 1, "audio": "", "is_final": True,
                }}))
                if self.send_trailing_complete:
                    await ws.send(json.dumps(
                        {"type": "complete", "message": "Streaming completed", "request_id": "fake-tts"}
                    ))
        except ConnectionClosed:
            pass

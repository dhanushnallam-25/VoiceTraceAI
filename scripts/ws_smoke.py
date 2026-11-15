"""Smoke test of the local `/ws` transport against a RUNNING backend, over a real socket.

    uvicorn backend.main:app --host 127.0.0.1 --port 8765      # in another terminal
    python -m scripts.ws_smoke
    python -m scripts.ws_smoke --audio tests/fixtures/audio/local/hi-IN_test1.ogg --seconds 5

Acts like the extension: checks that a web-page Origin and a wrong token are refused, performs
the hello/ready handshake, measures ping round trips, streams audio at real-time pace in
1,024-byte frames and stops cleanly. It reports whatever the server sends back — at this
milestone the server runs the transport-only pipeline, so no subtitles or audio are expected.
Exit codes: 0 all checks passed · 1 a check failed · 2 cannot run (config / server down).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from backend.audio_processor import FRAME_BYTES, AudioError, load_audio_file
from backend.config import Settings

EXTENSION_ORIGIN = "chrome-extension://voicetracesmoketestvoicetracesmok"
FRAME_SECONDS = FRAME_BYTES / 2 / 16_000


class Report:
    def __init__(self) -> None:
        self.failed = 0

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.failed += not ok
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" - {detail}" if detail else ""))
        return ok


async def expect_refused_origin(url: str, report: Report) -> None:
    try:
        async with connect(url, origin="https://evil.example", open_timeout=5):
            report.check("web-page Origin is refused", False, "connection was accepted")
    except InvalidStatus as exc:
        report.check("web-page Origin is refused", exc.response.status_code == 403, f"HTTP {exc.response.status_code}")


async def expect_refused_token(url: str, report: Report) -> None:
    async with connect(url, origin=EXTENSION_ORIGIN, open_timeout=5) as ws:
        await ws.send(json.dumps({"type": "hello", "token": "definitely-wrong", "target_lang": "en-IN"}))
        first = json.loads(await asyncio.wait_for(ws.recv(), 5))
        try:
            await asyncio.wait_for(ws.recv(), 5)
            code = None
        except ConnectionClosed:
            code = ws.close_code
        report.check("wrong token is refused", first.get("code") == "unauthorized" and code == 4401,
                     f"error code {first.get('code')!r}, close code {code}")


async def session(url: str, token: str, pcm: bytes, target_lang: str, report: Report) -> None:
    async with connect(url, origin=EXTENSION_ORIGIN, open_timeout=5, max_size=4 << 20) as ws:
        started = time.monotonic()
        await ws.send(json.dumps({"type": "hello", "token": token, "target_lang": target_lang, "client_version": "ws_smoke"}))
        ready = json.loads(await asyncio.wait_for(ws.recv(), 5))
        if not report.check("hello → ready handshake", ready.get("type") == "ready",
                            f"{(time.monotonic() - started) * 1000:.0f} ms, session {ready.get('session_id', '?')[:8]}, "
                            f"providers {ready.get('providers')}" if ready.get("type") == "ready" else json.dumps(ready)):
            return

        received: list[dict] = []
        binary_bytes = 0
        pongs: asyncio.Queue[float] = asyncio.Queue()

        async def reader() -> None:
            nonlocal binary_bytes
            try:
                async for frame in ws:
                    if isinstance(frame, bytes):
                        binary_bytes += len(frame)
                        continue
                    message = json.loads(frame)
                    if message.get("type") == "pong":
                        pongs.put_nowait(time.monotonic())
                    else:
                        received.append(message)
            except ConnectionClosed:
                pass

        reader_task = asyncio.create_task(reader())

        async def ping() -> float:
            sent = time.monotonic()
            await ws.send(json.dumps({"type": "ping", "t": sent}))
            return (await asyncio.wait_for(pongs.get(), 5) - sent) * 1000

        try:
            trips = [await ping() for _ in range(5)]
            report.check("ping → pong", True, f"round trip min {min(trips):.1f} / avg {sum(trips) / len(trips):.1f} / max {max(trips):.1f} ms")
        except TimeoutError:
            report.check("ping → pong", False, "no pong within 5 s")
            reader_task.cancel()
            return

        frames = [pcm[i : i + FRAME_BYTES] for i in range(0, len(pcm) - FRAME_BYTES + 1, FRAME_BYTES)]
        stream_started = time.monotonic()
        for index, frame in enumerate(frames):
            delay = stream_started + index * FRAME_SECONDS - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            await ws.send(frame)
        elapsed = time.monotonic() - stream_started
        audio_seconds = len(frames) * FRAME_SECONDS
        try:
            after = await ping()
            report.check("audio streamed at real-time pace, server still responsive", True,
                         f"{len(frames)} frames / {audio_seconds:.2f} s of audio in {elapsed:.2f} s; ping after stream {after:.1f} ms")
        except TimeoutError:
            report.check("audio streamed at real-time pace, server still responsive", False, "no pong after streaming")

        await ws.send(json.dumps({"type": "config_update", "target_lang": "kn-IN"}))
        await asyncio.sleep(0.3)
        report.check("config_update acknowledged",
                     any(m.get("code") == "config_updated" for m in received))

        await ws.send(json.dumps({"type": "stop"}))
        await asyncio.wait_for(reader_task, 5)
        report.check("stop → clean close", ws.close_code == 1000, f"close code {ws.close_code}")

        errors = [m for m in received if m.get("type") == "error"]
        report.check("no error messages from the server", not errors, json.dumps(errors) if errors else "")
        print("\n  Messages received from the server during the session:")
        for message in received:
            print(f"    {message.get('type')}: {message.get('code') or message.get('text') or ''} {message.get('message', '')}")
        subtitles = [m for m in received if m.get("type") in ("transcript_final", "translation")]
        print(f"  Subtitles received: {len(subtitles)} · translated audio received: {binary_bytes} bytes")


async def run(args: argparse.Namespace, settings: Settings, pcm: bytes) -> int:
    base = f"{settings.host}:{args.port or settings.port}"
    url = f"ws://{base}/ws"
    report = Report()
    print(f"Backend: http://{base}")
    try:
        async with httpx.AsyncClient(timeout=5) as http:
            health = (await http.get(f"http://{base}/health")).json()
    except httpx.HTTPError as exc:
        print(f"CANNOT RUN: backend is not reachable at http://{base} ({type(exc).__name__}). Start it with:\n"
              f"  uvicorn backend.main:app --host {settings.host} --port {args.port or settings.port}", file=sys.stderr)
        return 2
    report.check("/health", health.get("status") == "ok",
                 f"version {health.get('version')}, protocol {health.get('protocol_version')}, client_token set: {health['credentials'].get('client_token')}")

    await expect_refused_origin(url, report)
    await expect_refused_token(url, report)
    await session(url, settings.client_token.get_secret_value(), pcm, args.target_lang, report)

    async with httpx.AsyncClient(timeout=5) as http:
        active = (await http.get(f"http://{base}/health")).json().get("active_sessions")
    report.check("session removed after close", active == 0, f"active_sessions = {active}")
    print(f"\n{'ALL CHECKS PASSED' if not report.failed else f'{report.failed} CHECK(S) FAILED'}")
    return 1 if report.failed else 0


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--audio", type=Path, help="speech file to stream (default: 3 s of silence)")
    parser.add_argument("--seconds", type=float, default=3.0, help="how much audio to send")
    parser.add_argument("--target-lang", default="en-IN")
    parser.add_argument("--port", type=int, default=None)
    args = parser.parse_args(argv)

    settings = Settings()
    if settings.client_token is None:
        print("CANNOT RUN: VOICETRACE_CLIENT_TOKEN is not set. Run `python -m scripts.generate_client_token` "
              "and restart the backend.", file=sys.stderr)
        return 2
    if args.audio:
        try:
            pcm = load_audio_file(args.audio).pcm[: int(args.seconds * 32_000)]
        except AudioError as exc:
            print(f"CANNOT RUN: {exc}", file=sys.stderr)
            return 2
    else:
        pcm = bytes(int(args.seconds * 32_000))
    return asyncio.run(run(args, settings, pcm))


if __name__ == "__main__":
    raise SystemExit(main())

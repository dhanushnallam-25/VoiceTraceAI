"""End-to-end smoke test: stream real recordings through a RUNNING backend's `/ws` and collect
the real subtitles and translated speech that come back.

    uvicorn backend.main:app --host 127.0.0.1 --port 8765      # in another terminal
    python -m scripts.pipeline_smoke                            # the Hindi and Telugu recordings
    python -m scripts.pipeline_smoke my_clip.wav --target-lang kn-IN

Acts like the extension during a call: sends the file at real-time pace in 1,024-byte frames,
keeps sending silence afterwards (as a live call would), prints each original and translated
subtitle as it arrives, saves the translated speech to `tts_output/pipeline_<clip>_<lang>.wav`
and reports latency. Nothing is mocked here; if the backend is in transport-only mode or uses
the mock translator the report says so and the run fails.
Exit codes: 0 every clip produced subtitles and speech · 1 a clip failed · 2 cannot run.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from backend.audio_processor import FRAME_BYTES, AudioError, load_audio_file, silence, write_wav
from backend.config import PROJECT_ROOT, Settings

EXTENSION_ORIGIN = "chrome-extension://voicetracesmoketestvoicetracesmok"
FRAME_SECONDS = FRAME_BYTES / 2 / 16_000
DEFAULT_CLIPS = (
    PROJECT_ROOT / "tests" / "fixtures" / "audio" / "local" / "hi-IN_test1.ogg",
    PROJECT_ROOT / "tests" / "fixtures" / "audio" / "local" / "te-IN_test2.ogg",
)
DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "tts_output"


@dataclass
class Utterance:
    message_id: str
    original: str | None = None
    detected_lang: str | None = None
    translation: str | None = None
    passthrough: bool = False
    is_mock: bool = False
    warnings: list[str] = field(default_factory=list)
    sample_rate: int | None = None
    voice: str | None = None
    audio_bytes: int = 0
    aborted: bool = False
    error: str | None = None
    finished: bool = False
    # Client clock, seconds since the first audio frame was sent
    t_transcript: float | None = None
    t_translation: float | None = None
    t_first_audio: float | None = None
    t_audio_end: float | None = None
    # Server-side stage timings (the `metrics` message)
    metrics: dict = field(default_factory=dict)
    pcm: bytes = field(default=b"", repr=False)

    @property
    def speech_seconds(self) -> float:
        return self.audio_bytes / 2 / self.sample_rate if self.sample_rate else 0.0


@dataclass
class ClipResult:
    clip: str
    target_lang: str
    clip_seconds: float = 0.0
    providers: dict | None = None
    utterances: list[Utterance] = field(default_factory=list)
    errors: list[dict] = field(default_factory=list)
    statuses: list[str] = field(default_factory=list)
    failure: str | None = None
    wav_path: str | None = None
    wav_seconds: float = 0.0
    end_of_speech_s: float | None = None  # when the last frame of real audio was sent

    @property
    def ok(self) -> bool:
        return (
            self.failure is None and not self.errors and bool(self.utterances)
            and all(u.translation and (u.audio_bytes or u.passthrough) and not u.aborted for u in self.utterances)
        )


async def run_clip(
    url: str,
    token: str,
    path: Path,
    target_lang: str,
    out_dir: Path,
    *,
    settle_s: float = 4.0,
    max_wait_s: float = 45.0,
) -> ClipResult:
    result = ClipResult(clip=path.name, target_lang=target_lang)
    try:
        audio = await asyncio.to_thread(load_audio_file, path)
    except AudioError as exc:
        result.failure = str(exc)
        return result
    result.clip_seconds = round(audio.duration_s, 2)
    frames = [audio.pcm[i : i + FRAME_BYTES] for i in range(0, len(audio.pcm), FRAME_BYTES)]
    frames[-1] = frames[-1].ljust(FRAME_BYTES, b"\x00")
    quiet = silence(FRAME_SECONDS)

    by_id: dict[str, Utterance] = {}
    pipeline_state = asyncio.Event()
    last_activity = time.monotonic()
    stream_started = 0.0
    pending_chunk: Utterance | None = None

    def utterance(message_id: str) -> Utterance:
        if message_id not in by_id:
            by_id[message_id] = Utterance(message_id=message_id)
            result.utterances.append(by_id[message_id])
        return by_id[message_id]

    try:
        async with connect(url, origin=EXTENSION_ORIGIN, open_timeout=5, max_size=8 << 20) as ws:
            await ws.send(json.dumps({
                "type": "hello", "token": token, "target_lang": target_lang, "client_version": "pipeline_smoke",
            }))
            ready = json.loads(await asyncio.wait_for(ws.recv(), 10))
            if ready.get("type") != "ready":
                result.failure = f"handshake refused: {ready.get('code')}: {ready.get('message')}"
                return result
            result.providers = ready["providers"]

            async def reader() -> None:
                nonlocal last_activity, pending_chunk
                try:
                    async for frame in ws:
                        now = time.monotonic()
                        if isinstance(frame, bytes):
                            if pending_chunk is not None:
                                pending_chunk.pcm += frame
                                pending_chunk.audio_bytes += len(frame)
                                pending_chunk = None
                            last_activity = now
                            continue
                        message = json.loads(frame)
                        kind = message.get("type")
                        at = round(now - stream_started, 3) if stream_started else 0.0
                        if kind == "status":
                            result.statuses.append(message["code"])
                            if message["code"] in ("pipeline_ready", "transport_only"):
                                pipeline_state.set()
                        elif kind == "error":
                            pipeline_state.set()
                            if message.get("message_id"):
                                u = utterance(message["message_id"])
                                u.error = f"{message['code']}: {message['message']}"
                            result.errors.append({k: message.get(k) for k in ("code", "message", "message_id", "retryable")})
                        elif kind == "transcript_final":
                            u = utterance(message["message_id"])
                            u.original, u.detected_lang, u.t_transcript = message["text"], message.get("detected_lang"), at
                            print(f"  +{at:6.2f}s  [{u.detected_lang}] {u.original}")
                        elif kind == "translation":
                            u = utterance(message["message_id"])
                            u.translation, u.t_translation = message["text"], at
                            u.passthrough, u.is_mock = message.get("passthrough", False), message.get("is_mock", False)
                            u.warnings = list(message.get("warnings", ()))
                            print(f"  +{at:6.2f}s  [{message['target_lang']}] {u.translation}")
                        elif kind == "audio_start":
                            u = utterance(message["message_id"])
                            u.sample_rate, u.voice = message["sample_rate"], message.get("voice")
                        elif kind == "audio_chunk":
                            u = utterance(message["message_id"])
                            if u.t_first_audio is None:
                                u.t_first_audio = at
                            pending_chunk = u
                        elif kind == "audio_end":
                            u = utterance(message["message_id"])
                            u.t_audio_end, u.aborted = at, message.get("aborted", False)
                        elif kind == "metrics":
                            u = utterance(message["message_id"])
                            u.metrics = {k: v for k, v in message.items() if k not in ("type", "session_id", "message_id")}
                            u.finished = True
                        if kind not in ("speech_state", "pong"):
                            last_activity = now
                except ConnectionClosed:
                    pass

            reader_task = asyncio.create_task(reader())
            try:
                await asyncio.wait_for(pipeline_state.wait(), 20)
            except TimeoutError:
                result.failure = "the backend never reported that the pipeline was ready"
            if "transport_only" in result.statuses:
                result.failure = "the backend is in transport-only mode (credentials missing): no speech pipeline to test"
            if result.failure is None and "pipeline_ready" not in result.statuses:
                result.failure = f"the pipeline did not start: {result.errors}"

            if result.failure is None:
                stream_started = time.monotonic()
                index = 0

                async def send_next(frame: bytes) -> None:
                    nonlocal index
                    delay = stream_started + index * FRAME_SECONDS - time.monotonic()
                    if delay > 0:
                        await asyncio.sleep(delay)
                    await ws.send(frame)
                    index += 1

                for frame in frames:
                    await send_next(frame)
                end_of_speech = time.monotonic()
                result.end_of_speech_s = round(end_of_speech - stream_started, 3)
                last_activity = max(last_activity, end_of_speech)
                # Keep the "call" going with silence, as a live tab would, until everything that
                # was said has been transcribed, translated and spoken.
                while True:
                    await send_next(quiet)
                    now = time.monotonic()
                    settled = all(u.finished or u.error for u in result.utterances)
                    if settled and now - last_activity >= settle_s:
                        break
                    if now - end_of_speech >= max_wait_s:
                        result.failure = f"gave up waiting {max_wait_s:.0f}s after the audio ended"
                        break
                    if reader_task.done():
                        result.failure = f"the server closed the connection (code {ws.close_code})"
                        break
            try:
                await ws.send(json.dumps({"type": "stop"}))
                await asyncio.wait_for(reader_task, 5)
            except (ConnectionClosed, TimeoutError):
                reader_task.cancel()
    except (OSError, TimeoutError, ConnectionClosed) as exc:
        result.failure = f"connection problem: {type(exc).__name__}: {exc}"
        return result

    spoken = [u for u in result.utterances if u.pcm and u.sample_rate]
    if spoken:
        rate = spoken[0].sample_rate
        gap = silence(0.4, rate)
        pcm = gap.join(u.pcm[: len(u.pcm) - (len(u.pcm) % 2)] for u in spoken if u.sample_rate == rate)
        wav = out_dir / f"pipeline_{path.stem}_{target_lang}.wav"
        await asyncio.to_thread(write_wav, wav, pcm, rate)
        result.wav_path, result.wav_seconds = str(wav), round(len(pcm) / 2 / rate, 2)
    return result


def print_report(r: ClipResult) -> None:
    out = print
    out("-" * 78)
    out(f"Result for {r.clip} → {r.target_lang}: {'OK' if r.ok else 'FAILED'}")
    if r.providers:
        out(f"  Providers : stt={r.providers['stt']} translation={r.providers['translation']} tts={r.providers['tts']}"
            + ("   *** MOCK PROVIDER ACTIVE ***" if r.providers.get("mock") else ""))
    if r.failure:
        out(f"  FAILURE   : {r.failure}")
    for error in r.errors:
        out(f"  ERROR     : {error}")
    out(f"  Clip {r.clip_seconds}s · utterances {len(r.utterances)} · statuses {r.statuses}")
    for u in r.utterances:
        m = u.metrics
        out(f"  {u.message_id}  [{u.detected_lang}→{r.target_lang}]" + (f"  warnings={u.warnings}" if u.warnings else ""))
        out(f"    original   : {u.original}")
        out(f"    translation: {u.translation}" + ("  (same language, not spoken)" if u.passthrough and not u.audio_bytes else ""))
        if u.error:
            out(f"    error      : {u.error}")
        if u.audio_bytes:
            out(f"    speech     : {u.speech_seconds:.2f}s, voice {u.voice}, {u.sample_rate} Hz" + ("  ABORTED" if u.aborted else ""))
        out(f"    server     : stt {m.get('stt_latency_ms')} ms · translate {m.get('translation_latency_ms')} ms · "
            f"tts first chunk {m.get('tts_first_chunk_ms')} ms · transcript→first audio {m.get('transcript_to_first_audio_ms')} ms")
        out(f"    arrived at : transcript +{u.t_transcript}s · translation +{u.t_translation}s · first audio +{u.t_first_audio}s")
    last = r.utterances[-1] if r.utterances else None
    if last and r.end_of_speech_s is not None and last.t_transcript is not None and last.t_transcript >= r.end_of_speech_s:
        def after(t: float | None) -> str:
            return "n/a" if t is None else f"{(t - r.end_of_speech_s) * 1000:.0f} ms"
        out(f"  END-TO-END for the last utterance, measured by this client from the moment the last "
            f"frame of speech was sent:")
        out(f"    original subtitle {after(last.t_transcript)} · translated subtitle {after(last.t_translation)} · "
            f"first translated audio {after(last.t_first_audio)}")
        out("    (includes the speech recogniser's end-of-utterance silence wait)")
    if r.wav_path:
        out(f"  Translated speech saved: {r.wav_path} ({r.wav_seconds}s)")


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("clips", nargs="*", type=Path, help="speech files (default: the Hindi and Telugu recordings)")
    parser.add_argument("--target-lang", default="en-IN")
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--report", type=Path, default=None, help="write a JSON report here")
    args = parser.parse_args(argv)

    settings = Settings()
    if settings.client_token is None:
        print("CANNOT RUN: VOICETRACE_CLIENT_TOKEN is not set. Run `python -m scripts.generate_client_token`.", file=sys.stderr)
        return 2
    base = f"{settings.host}:{args.port or settings.port}"
    try:
        health = httpx.get(f"http://{base}/health", timeout=5).json()
    except httpx.HTTPError as exc:
        print(f"CANNOT RUN: backend is not reachable at http://{base} ({type(exc).__name__}). Start it with:\n"
              f"  uvicorn backend.main:app --host {settings.host} --port {args.port or settings.port}", file=sys.stderr)
        return 2
    print(f"Backend http://{base} · pipeline: {health.get('pipeline')} · missing credentials: {health.get('missing_credentials')}")

    clips = args.clips or [c for c in DEFAULT_CLIPS if c.is_file()]
    if not clips:
        print("CANNOT RUN: no clips given and the default recordings are not in tests/fixtures/audio/local/.", file=sys.stderr)
        return 2

    results = []
    for clip in clips:
        print("=" * 78)
        print(f"Streaming {clip.name} → {args.target_lang} (subtitles appear as they arrive)")
        result = asyncio.run(run_clip(
            f"ws://{base}/ws", settings.client_token.get_secret_value(), clip, args.target_lang, args.out_dir
        ))
        print_report(result)
        results.append(result)
    print("=" * 78)
    print(f"{sum(r.ok for r in results)}/{len(results)} clips produced subtitles and translated speech.")
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        payload = [{k: v for k, v in asdict(r).items()} for r in results]
        for clip_payload in payload:
            for u in clip_payload["utterances"]:
                u.pop("pcm", None)
        args.report.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"JSON report: {args.report}")
    return 0 if all(r.ok for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())

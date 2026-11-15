"""Live smoke test: stream a real audio file to Gnani Prisma v3.0 and report what came back.

    python -m scripts.prisma_smoke path/to/speech.wav
    python -m scripts.prisma_smoke clip.wav --expected-lang kn-IN --expected-text "ನಮಸ್ಕಾರ ..."

Nothing here is mocked. If the API key is missing or the service refuses us, the script says so
and exits non-zero. Exit codes: 0 transcribed · 2 config/audio problem · 3 authentication failed
· 4 connection failed · 5 connected but nothing was transcribed.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import time
import unicodedata
from dataclasses import asdict, dataclass, field
from pathlib import Path

from backend.audio_processor import (
    FRAME_BYTES,
    TARGET_SAMPLE_RATE,
    AudioError,
    PcmAudio,
    load_audio_file,
    rms_dbfs,
    silence,
)
from backend.config import PRISMA_LANGUAGES, ConfigError, Settings
from backend.gnani_prisma import (
    PrismaAuthError,
    PrismaClosed,
    PrismaConfig,
    PrismaConnectionError,
    PrismaError,
    PrismaProcessing,
    PrismaServerError,
    PrismaSpeechStart,
    PrismaStreamClient,
    PrismaTranscript,
)

FRAME_SECONDS = (FRAME_BYTES // 2) / TARGET_SAMPLE_RATE  # 0.032 s


# --------------------------------------------------------------------------- accuracy


def normalise(text: str) -> str:
    """NFC, lower-case, drop punctuation/symbols, collapse whitespace."""
    text = unicodedata.normalize("NFC", text).lower()
    text = "".join(" " if unicodedata.category(ch)[0] in "PS" else ch for ch in text)
    return re.sub(r"\s+", " ", text).strip()


def edit_distance(ref: list[str], hyp: list[str]) -> int:
    previous = list(range(len(hyp) + 1))
    for i, r in enumerate(ref, 1):
        current = [i]
        for j, h in enumerate(hyp, 1):
            current.append(min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (r != h)))
        previous = current
    return previous[-1]


def error_rates(reference: str, hypothesis: str) -> tuple[float, float]:
    """(WER, CER) after normalisation. Reference must be non-empty."""
    ref, hyp = normalise(reference), normalise(hypothesis)
    ref_words, ref_chars = ref.split(), list(ref.replace(" ", ""))
    wer = edit_distance(ref_words, hyp.split()) / max(1, len(ref_words))
    cer = edit_distance(ref_chars, list(hyp.replace(" ", ""))) / max(1, len(ref_chars))
    return wer, cer


# --------------------------------------------------------------------------- result model


@dataclass
class SegmentResult:
    index: int | None
    segment_id: str | None
    text: str
    detected_language_code: str | None
    audio_duration_ms: float | None
    server_latency_ms: float | None
    processing_to_transcript_ms: float | None
    arrived_at_s: float  # seconds after streaming started


@dataclass
class SmokeResult:
    audio_file: str
    audio_duration_s: float
    audio_rms_dbfs: float
    language_code_sent: str
    model: str
    authenticated: bool = False
    websocket_connected: bool = False
    connect_ms: float | None = None
    request_id: str | None = None
    segments: list[SegmentResult] = field(default_factory=list)
    server_errors: list[str] = field(default_factory=list)
    failure: str | None = None
    failure_kind: str | None = None  # auth | connection | handshake | send
    close_code: int | None = None
    close_reason: str = ""
    frames_sent: int = 0
    speech_start_events: int = 0
    end_of_audio_to_last_transcript_ms: float | None = None
    expected_lang: str | None = None
    expected_text: str | None = None
    wer: float | None = None
    cer: float | None = None

    @property
    def transcript(self) -> str:
        return " ".join(s.text for s in self.segments if s.text).strip()

    @property
    def detected_languages(self) -> list[str]:
        return sorted({s.detected_language_code for s in self.segments if s.detected_language_code})

    @property
    def transcribed(self) -> bool:
        return bool(self.transcript)


# --------------------------------------------------------------------------- streaming


async def run_smoke(
    config: PrismaConfig,
    audio: PcmAudio,
    result: SmokeResult,
    *,
    trailing_silence_s: float = 1.0,
    tail_wait_s: float = 6.0,
) -> SmokeResult:
    """Stream `audio` at real-time cadence, then collect events until the server goes quiet."""
    client = PrismaStreamClient(config)
    try:
        connected = await client.connect()
    except PrismaAuthError as exc:
        result.failure, result.failure_kind = str(exc), "auth"
        return result
    except PrismaConnectionError as exc:
        # The TCP/TLS/HTTP exchange failed for a reason other than credentials.
        result.failure, result.failure_kind = str(exc), "connection"
        return result
    except PrismaError as exc:
        # Socket opened (so the key was accepted) but the session was refused.
        result.authenticated = True
        result.failure, result.failure_kind = str(exc), "handshake"
        return result

    result.authenticated = True
    result.websocket_connected = True
    result.connect_ms = round((client.connect_duration_s or 0) * 1000, 1)
    result.request_id = connected.request_id

    stream_started = time.monotonic()
    end_of_audio_at: float | None = None
    last_event_at = stream_started
    done_sending = asyncio.Event()

    async def send() -> None:
        nonlocal end_of_audio_at
        payload = audio.pcm + silence(trailing_silence_s, audio.sample_rate)
        speech_frames = -(-len(audio.pcm) // FRAME_BYTES)
        try:
            for i in range(0, len(payload), FRAME_BYTES):
                # Absolute schedule so pacing does not drift: frame n goes out at n * 32 ms.
                due = stream_started + (i // FRAME_BYTES) * FRAME_SECONDS
                delay = due - time.monotonic()
                if delay > 0:
                    await asyncio.sleep(delay)
                await client.send_audio(payload[i : i + FRAME_BYTES])
                if i // FRAME_BYTES + 1 == speech_frames:
                    end_of_audio_at = time.monotonic()
            await client.commit()
        except PrismaError as exc:
            result.failure, result.failure_kind = f"send failed: {exc}", "send"
        finally:
            done_sending.set()

    async def receive() -> None:
        nonlocal last_event_at
        processing_at: float | None = None
        async for event in client.events():
            last_event_at = event.received_at
            if isinstance(event, PrismaSpeechStart):
                result.speech_start_events += 1
            elif isinstance(event, PrismaProcessing):
                processing_at = event.received_at
            elif isinstance(event, PrismaTranscript):
                gap = None if processing_at is None else (event.received_at - processing_at) * 1000
                processing_at = None
                result.segments.append(
                    SegmentResult(
                        index=event.segment_index,
                        segment_id=event.segment_id,
                        text=event.text,
                        detected_language_code=event.detected_language_code,
                        audio_duration_ms=event.audio_duration_ms,
                        server_latency_ms=event.server_latency_ms,
                        processing_to_transcript_ms=None if gap is None else round(gap, 1),
                        arrived_at_s=round(event.received_at - stream_started, 3),
                    )
                )
                if end_of_audio_at is not None and event.received_at >= end_of_audio_at:
                    result.end_of_audio_to_last_transcript_ms = round(
                        (event.received_at - end_of_audio_at) * 1000, 1
                    )
            elif isinstance(event, PrismaServerError):
                result.server_errors.append(event.message)
            elif isinstance(event, PrismaClosed):
                result.close_code, result.close_reason = event.code, event.reason

    sender = asyncio.create_task(send())
    receiver = asyncio.create_task(receive())
    await done_sending.wait()
    # Wait until nothing has arrived for `tail_wait_s` (or the server closed on us).
    while not receiver.done():
        quiet_for = time.monotonic() - max(last_event_at, end_of_audio_at or stream_started)
        if quiet_for >= tail_wait_s:
            break
        await asyncio.sleep(0.1)
    await client.close()
    await asyncio.gather(sender, receiver)
    result.frames_sent = client.frames_sent
    return result


def score(result: SmokeResult) -> None:
    if result.expected_text and result.transcribed:
        result.wer, result.cer = (round(v, 4) for v in error_rates(result.expected_text, result.transcript))


# --------------------------------------------------------------------------- reporting


def _yes(flag: bool) -> str:
    return "YES" if flag else "NO"


def print_report(r: SmokeResult) -> None:
    out = print
    out("=" * 72)
    out("GNANI PRISMA LIVE SMOKE TEST")
    out("=" * 72)
    out(f"Audio file           : {r.audio_file}")
    out(f"Audio                : {r.audio_duration_s:.2f} s, level {r.audio_rms_dbfs:.1f} dBFS")
    out(f"Request              : model={r.model} language_code={r.language_code_sent}")
    out("-" * 72)
    out(f"1. Authentication    : {_yes(r.authenticated)}")
    out(f"2. WebSocket session : {_yes(r.websocket_connected)}"
        + (f"  (connect {r.connect_ms:.0f} ms, request_id {r.request_id})" if r.websocket_connected else ""))
    out(f"3. Audio transcribed : {_yes(r.transcribed)}  ({len(r.segments)} segment(s), "
        f"{r.frames_sent} frames sent, {r.speech_start_events} speech_start)")
    if r.failure:
        out(f"   FAILURE           : {r.failure}")
    for s in r.segments:
        out(f"   [{s.index}] lang={s.detected_language_code} dur={s.audio_duration_ms} ms "
            f"server_latency={s.server_latency_ms} ms "
            f"processing→transcript={s.processing_to_transcript_ms} ms at +{s.arrived_at_s}s")
        out(f"       {s.text}")
    if r.transcribed:
        out(f"   Original transcript : {r.transcript}")
        names = [f"{c} ({PRISMA_LANGUAGES.get(c, '?')})" for c in r.detected_languages]
        out(f"   Detected language   : {', '.join(names) or 'not reported by the API'}")
    out("4. Accuracy")
    if not r.transcribed:
        out("   not measurable — no transcript")
    else:
        if r.expected_lang:
            ok = r.detected_languages == [r.expected_lang]
            out(f"   Language detection : expected {r.expected_lang}, got {r.detected_languages} → "
                f"{'MATCH' if ok else 'MISMATCH'}")
        if r.wer is not None:
            out(f"   Reference          : {r.expected_text}")
            out(f"   WER {r.wer:.1%} · CER {r.cer:.1%}  (normalised: case/punctuation ignored)")
        else:
            out("   No reference text supplied — WER/CER not computed. Review the transcript above"
                " by ear, or rerun with --expected-text / a sibling .txt file.")
    out("5. Latency and errors")
    lat = [s.server_latency_ms for s in r.segments if s.server_latency_ms is not None]
    gaps = [s.processing_to_transcript_ms for s in r.segments if s.processing_to_transcript_ms is not None]
    if r.connect_ms is not None:
        out(f"   Connect (handshake → `connected`)        : {r.connect_ms:.0f} ms")
    if lat:
        out(f"   Server-reported transcription latency    : min {min(lat):.0f} / "
            f"avg {sum(lat) / len(lat):.0f} / max {max(lat):.0f} ms")
    if gaps:
        out(f"   Client-measured `processing`→`transcript`: min {min(gaps):.0f} / "
            f"avg {sum(gaps) / len(gaps):.0f} / max {max(gaps):.0f} ms")
    if r.end_of_audio_to_last_transcript_ms is not None:
        out(f"   End of speech audio sent → last transcript: {r.end_of_audio_to_last_transcript_ms:.0f} ms"
            " (includes the server's end-of-utterance silence wait)")
    out(f"   Server error frames : {r.server_errors or 'none'}")
    out(f"   Close               : code={r.close_code} reason={r.close_reason!r}")
    out("=" * 72)


def exit_code(r: SmokeResult) -> int:
    if r.transcribed:
        return 0
    if r.websocket_connected:
        return 5
    return 3 if r.failure_kind == "auth" else 4


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):  # Indic text on a Windows console
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("audio", type=Path, help="speech file (WAV/FLAC/OGG/MP3)")
    parser.add_argument("--language", default=None, help="language_code header (default: PRISMA_LANGUAGE_CODE)")
    parser.add_argument("--expected-lang", default=None, help="e.g. kn-IN; default: file name prefix if it is a code")
    parser.add_argument("--expected-text", default=None, help="reference transcript; default: sibling .txt file")
    parser.add_argument("--tail-wait", type=float, default=6.0, help="seconds of quiet before giving up")
    parser.add_argument("--report", type=Path, default=None, help="write a JSON report here")
    args = parser.parse_args(argv)

    try:
        settings = Settings()
        overrides = {"language_code": args.language} if args.language else {}
        config = PrismaConfig.from_settings(settings, **overrides)
        audio = load_audio_file(args.audio)
    except (ConfigError, AudioError, ValueError) as exc:
        print(f"CANNOT RUN: {exc}", file=sys.stderr)
        return 2

    level = rms_dbfs(audio.pcm)
    if level < -60:
        print(f"CANNOT RUN: {args.audio.name} is silent ({level:.1f} dBFS) — not a speech sample.", file=sys.stderr)
        return 2

    expected_text = args.expected_text
    sibling = args.audio.with_suffix(".txt")
    if expected_text is None and sibling.is_file():
        expected_text = sibling.read_text(encoding="utf-8").strip() or None
    expected_lang = args.expected_lang
    prefix = args.audio.name.split("_", 1)[0]
    if expected_lang is None and prefix in PRISMA_LANGUAGES:
        expected_lang = prefix

    result = SmokeResult(
        audio_file=str(args.audio),
        audio_duration_s=round(audio.duration_s, 3),
        audio_rms_dbfs=round(level, 1),
        language_code_sent=config.language_code,
        model=config.model,
        expected_lang=expected_lang,
        expected_text=expected_text,
    )
    asyncio.run(run_smoke(config, audio, result, tail_wait_s=args.tail_wait))
    score(result)
    print_report(result)

    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        payload = asdict(result) | {"transcript": result.transcript, "detected_languages": result.detected_languages}
        args.report.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"JSON report: {args.report}")
    return exit_code(result)


if __name__ == "__main__":
    raise SystemExit(main())

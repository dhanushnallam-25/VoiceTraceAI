"""Live smoke test: synthesise real speech with Gnani Timbre and save playable WAV files.

    python -m scripts.timbre_smoke                       # English + Kannada defaults
    python -m scripts.timbre_smoke --lang hi-IN --text "नमस्ते, आप कैसे हैं?"
    python -m scripts.timbre_smoke --no-stt              # skip the Prisma round-trip check

Nothing is mocked. Each WAV is re-opened from disk to confirm its header and that it contains
sound. Unless `--no-stt` is given, the audio is also sent to Gnani Prisma and the transcript is
compared with the input text — an automated intelligibility check, not a substitute for
listening. Exit codes: 0 all OK · 2 config problem · 3 authentication failed · 4 connection
failed · 5 synthesis failed or audio invalid.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

import soundfile as sf

from backend.audio_processor import (
    PcmAudio,
    float_to_pcm16,
    pcm16_to_float,
    peak_dbfs,
    resample,
    rms_dbfs,
    write_wav,
)
from backend.config import PROJECT_ROOT, TIMBRE_LANGUAGES, ConfigError, Settings
from backend.gnani_prisma import PrismaConfig
from backend.gnani_timbre import (
    TimbreAuthError,
    TimbreClient,
    TimbreConfig,
    TimbreConnectionError,
    TimbreError,
)
from scripts.prisma_smoke import SmokeResult, error_rates, run_smoke

DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "tts_output"
DEFAULT_TEXTS: dict[str, str] = {
    "en-IN": "Hello, welcome to Voice Trace. I will translate this call for you in real time.",
    "kn-IN": "ನಮಸ್ಕಾರ, ವಾಯ್ಸ್ ಟ್ರೇಸ್‌ಗೆ ಸ್ವಾಗತ. ನಾನು ಈ ಕರೆಯನ್ನು ನಿಮಗಾಗಿ ಅನುವಾದಿಸುತ್ತೇನೆ.",
}


@dataclass
class TtsResult:
    language: str
    text: str
    voice: str | None = None
    model: str | None = None
    ok: bool = False
    failure: str | None = None
    failure_kind: str | None = None  # auth | connection | synthesis | audio
    wav_path: str | None = None
    # What we asked Timbre for
    requested_sample_rate: int | None = None
    # What is in the WAV file on disk (read back with libsndfile)
    wav_sample_rate: int | None = None
    wav_channels: int | None = None
    wav_subtype: str | None = None
    wav_duration_s: float | None = None
    rms_dbfs: float | None = None
    peak_dbfs: float | None = None
    # Latency
    connect_ms: float | None = None
    first_chunk_ms: float | None = None
    total_ms: float | None = None
    chunk_count: int | None = None
    request_id: str | None = None
    # Prisma round trip
    stt_text: str | None = None
    stt_language: list[str] | None = None
    stt_wer: float | None = None
    stt_cer: float | None = None
    stt_failure: str | None = None


async def synthesise_one(
    client: TimbreClient, config: TimbreConfig, result: TtsResult, out_dir: Path
) -> bytes | None:
    try:
        audio = await client.synthesize(result.text, result.language, result.voice)
    except TimbreAuthError as exc:
        result.failure, result.failure_kind = str(exc), "auth"
        return None
    except TimbreConnectionError as exc:
        result.failure, result.failure_kind = str(exc), "connection"
        return None
    except (TimbreError, ValueError) as exc:
        result.failure, result.failure_kind = str(exc), "synthesis"
        return None

    stats = audio.stats
    result.voice, result.model = stats.voice, config.model
    result.requested_sample_rate = stats.sample_rate
    result.connect_ms = None if client.connect_duration_s is None else round(client.connect_duration_s * 1000, 1)
    result.first_chunk_ms = None if stats.first_chunk_ms is None else round(stats.first_chunk_ms, 1)
    result.total_ms = None if stats.total_ms is None else round(stats.total_ms, 1)
    result.chunk_count, result.request_id = stats.chunk_count, stats.request_id

    path = out_dir / f"timbre_{result.language}_{stats.voice}.wav"
    await asyncio.to_thread(write_wav, path, audio.pcm, stats.sample_rate)
    result.wav_path = str(path)

    # Verify the file as a player would see it, not from our own in-memory numbers.
    info = sf.info(str(path))
    result.wav_sample_rate, result.wav_channels = info.samplerate, info.channels
    result.wav_subtype, result.wav_duration_s = info.subtype, round(info.duration, 3)
    result.rms_dbfs, result.peak_dbfs = round(rms_dbfs(audio.pcm), 1), round(peak_dbfs(audio.pcm), 1)

    problems = []
    if info.format != "WAV" or info.subtype != "PCM_16" or info.channels != 1:
        problems.append(f"unexpected WAV layout {info.format}/{info.subtype}/{info.channels}ch")
    if info.duration < 0.3:
        problems.append(f"only {info.duration:.2f}s of audio")
    if result.rms_dbfs < -50:
        problems.append(f"audio is near-silent ({result.rms_dbfs} dBFS)")
    if problems:
        result.failure, result.failure_kind = "; ".join(problems), "audio"
        return None
    result.ok = True
    return audio.pcm


async def stt_round_trip(settings: Settings, result: TtsResult, pcm: bytes, sample_rate: int) -> None:
    """Send the synthesised audio to Prisma and compare the transcript with the input text."""
    pcm16k = float_to_pcm16(resample(pcm16_to_float(pcm), sample_rate, 16_000))
    audio = PcmAudio(pcm=pcm16k, sample_rate=16_000, source_sample_rate=sample_rate, source_channels=1)
    config = PrismaConfig.from_settings(settings, language_code="indic-auto")
    smoke = SmokeResult("<timbre output>", audio.duration_s, 0.0, config.language_code, config.model)
    await run_smoke(config, audio, smoke, tail_wait_s=5.0)
    if not smoke.transcribed:
        result.stt_failure = smoke.failure or "Prisma returned no transcript"
        return
    result.stt_text, result.stt_language = smoke.transcript, smoke.detected_languages
    result.stt_wer, result.stt_cer = (round(v, 4) for v in error_rates(result.text, smoke.transcript))


async def run(settings: Settings, config: TimbreConfig, results: list[TtsResult], out_dir: Path, stt: bool) -> None:
    client = TimbreClient(config)
    try:
        for result in results:
            pcm = await synthesise_one(client, config, result, out_dir)
            if result.failure_kind in ("auth", "connection") and not client.is_open:
                # Nothing else can work on this connection attempt; report the rest as not run.
                for other in results[results.index(result) + 1 :]:
                    other.failure, other.failure_kind = f"not run: {result.failure}", result.failure_kind
                break
            if pcm is not None and stt:
                await stt_round_trip(settings, result, pcm, config.sample_rate)
    finally:
        await client.close()


def print_report(results: list[TtsResult], stt: bool) -> None:
    out = print
    out("=" * 72)
    out("GNANI TIMBRE LIVE SMOKE TEST")
    out("=" * 72)
    for r in results:
        out(f"[{r.language}] {TIMBRE_LANGUAGES.get(r.language, r.language)} — {'OK' if r.ok else 'FAILED'}")
        out(f"   Text      : {r.text}")
        if r.failure:
            out(f"   FAILURE   : ({r.failure_kind}) {r.failure}")
        if r.wav_path:
            out(f"   Voice     : {r.voice} ({r.model})   request_id {r.request_id}")
            out(f"   WAV file  : {r.wav_path}")
            out(f"   Format    : WAV {r.wav_subtype}, {r.wav_channels} channel, {r.wav_sample_rate} Hz "
                f"(requested raw linear PCM at {r.requested_sample_rate} Hz), {r.wav_duration_s} s")
            out(f"   Level     : RMS {r.rms_dbfs} dBFS, peak {r.peak_dbfs} dBFS")
            rtf = None if not (r.total_ms and r.wav_duration_s) else r.total_ms / 1000 / r.wav_duration_s
            out(f"   Latency   : connect {r.connect_ms} ms · first audio chunk {r.first_chunk_ms} ms · "
                f"complete {r.total_ms} ms ({r.chunk_count} chunks"
                + (f", {rtf:.2f}× real time)" if rtf is not None else ")"))
        if stt and r.ok:
            if r.stt_failure:
                out(f"   STT check : could not run — {r.stt_failure}")
            else:
                out(f"   STT check : Prisma heard {r.stt_language}: {r.stt_text}")
                out(f"               vs input → WER {r.stt_wer:.1%} · CER {r.stt_cer:.1%}")
        out("-" * 72)
    out("Listen to the WAV files to judge voice quality — the checks above cannot do that.")
    out("=" * 72)


def exit_code(results: list[TtsResult]) -> int:
    if all(r.ok for r in results):
        return 0
    kinds = {r.failure_kind for r in results if not r.ok}
    if "auth" in kinds:
        return 3
    return 4 if "connection" in kinds else 5


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--lang", action="append", help="language code; repeatable (default: en-IN and kn-IN)")
    parser.add_argument("--text", help="text to speak (only with exactly one --lang)")
    parser.add_argument("--voice", help="voice name (only with exactly one --lang)")
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    parser.add_argument("--no-stt", action="store_true", help="skip the Prisma round-trip check")
    parser.add_argument("--report", type=Path, default=None, help="write a JSON report here")
    args = parser.parse_args(argv)

    languages = args.lang or list(DEFAULT_TEXTS)
    if (args.text or args.voice) and len(languages) != 1:
        parser.error("--text/--voice need exactly one --lang")
    missing = [lang for lang in languages if lang not in DEFAULT_TEXTS and not args.text]
    if missing:
        parser.error(f"no built-in sample text for {missing}; pass --text")

    try:
        settings = Settings()
        config = TimbreConfig.from_settings(settings)
    except (ConfigError, ValueError) as exc:
        print(f"CANNOT RUN: {exc}", file=sys.stderr)
        return 2

    results = [
        TtsResult(language=lang, text=args.text or DEFAULT_TEXTS[lang], voice=args.voice)
        for lang in languages
    ]
    asyncio.run(run(settings, config, results, args.out_dir, stt=not args.no_stt))
    print_report(results, stt=not args.no_stt)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(
            json.dumps([asdict(r) for r in results], ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"JSON report: {args.report}")
    return exit_code(results)


if __name__ == "__main__":
    raise SystemExit(main())

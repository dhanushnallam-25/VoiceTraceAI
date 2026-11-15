"""PCM helpers: decoding, mono downmix, resampling, Int16 conversion and fixed-size framing.

Prisma streaming wants raw mono signed 16-bit little-endian PCM in frames of exactly 512 samples
(1,024 bytes) — https://docs.gnani.ai/api/STT/stt-websocket ("Audio format & sending audio").
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

import numpy as np
import soundfile as sf

TARGET_SAMPLE_RATE = 16_000
SAMPLES_PER_FRAME = 512
BYTES_PER_SAMPLE = 2
FRAME_BYTES = SAMPLES_PER_FRAME * BYTES_PER_SAMPLE  # 1,024


class AudioError(ValueError):
    """Raised for unreadable or unusable audio input."""


@dataclass(frozen=True)
class PcmAudio:
    """Mono Int16 little-endian PCM plus what it was decoded from."""

    pcm: bytes
    sample_rate: int
    source_sample_rate: int
    source_channels: int

    @property
    def num_samples(self) -> int:
        return len(self.pcm) // BYTES_PER_SAMPLE

    @property
    def duration_s(self) -> float:
        return self.num_samples / self.sample_rate


def to_mono(samples: np.ndarray) -> np.ndarray:
    """Average channels. Accepts shape (n,) or (n, channels)."""
    if samples.ndim == 1:
        return samples
    if samples.ndim == 2:
        return samples.mean(axis=1)
    raise AudioError(f"unexpected audio array shape {samples.shape}")


def _lowpass(samples: np.ndarray, cutoff_ratio: float, taps: int = 127) -> np.ndarray:
    """Windowed-sinc low-pass FIR. `cutoff_ratio` is cutoff / source sample rate (0-0.5)."""
    n = np.arange(taps) - (taps - 1) / 2
    kernel = 2 * cutoff_ratio * np.sinc(2 * cutoff_ratio * n) * np.hamming(taps)
    kernel /= kernel.sum()
    return np.convolve(samples, kernel, mode="same")


def resample(samples: np.ndarray, src_rate: int, dst_rate: int) -> np.ndarray:
    """Resample mono float audio. Low-pass filters first when downsampling to avoid aliasing."""
    if src_rate <= 0 or dst_rate <= 0:
        raise AudioError("sample rates must be positive")
    samples = np.asarray(samples, dtype=np.float64)
    if src_rate == dst_rate or samples.size == 0:
        return samples.astype(np.float32)
    if dst_rate < src_rate:
        samples = _lowpass(samples, cutoff_ratio=0.45 * dst_rate / src_rate)
    out_len = int(round(samples.size * dst_rate / src_rate))
    src_positions = np.arange(out_len) * (src_rate / dst_rate)
    out = np.interp(src_positions, np.arange(samples.size), samples)
    return out.astype(np.float32)


def float_to_pcm16(samples: np.ndarray) -> bytes:
    """Float [-1, 1] → signed 16-bit little-endian bytes, with clipping."""
    clipped = np.clip(np.asarray(samples, dtype=np.float64), -1.0, 1.0)
    return (clipped * 32767.0).round().astype("<i2").tobytes()


def pcm16_to_float(pcm: bytes) -> np.ndarray:
    if len(pcm) % BYTES_PER_SAMPLE:
        raise AudioError("PCM16 byte length must be even")
    return np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0


def silence(duration_s: float, sample_rate: int = TARGET_SAMPLE_RATE) -> bytes:
    return bytes(int(round(duration_s * sample_rate)) * BYTES_PER_SAMPLE)


def rms_dbfs(pcm: bytes) -> float:
    """RMS level in dBFS; -inf for digital silence. Used to reject empty test input."""
    samples = pcm16_to_float(pcm)
    if samples.size == 0:
        return float("-inf")
    rms = float(np.sqrt(np.mean(np.square(samples, dtype=np.float64))))
    return float("-inf") if rms == 0 else 20 * float(np.log10(rms))


def load_audio_file(path: str | Path, target_rate: int = TARGET_SAMPLE_RATE) -> PcmAudio:
    """Decode any libsndfile-readable file to mono Int16 PCM at `target_rate`. Blocking."""
    path = Path(path)
    if not path.is_file():
        raise AudioError(f"audio file not found: {path}")
    try:
        samples, src_rate = sf.read(str(path), dtype="float32", always_2d=True)
    except Exception as exc:  # soundfile raises several unrelated types
        raise AudioError(f"could not decode {path.name}: {exc}") from exc
    if samples.shape[0] == 0:
        raise AudioError(f"{path.name} contains no audio samples")
    channels = samples.shape[1]
    mono = resample(to_mono(samples), int(src_rate), target_rate)
    return PcmAudio(
        pcm=float_to_pcm16(mono),
        sample_rate=target_rate,
        source_sample_rate=int(src_rate),
        source_channels=channels,
    )


class PcmFramer:
    """Re-chunks an arbitrary PCM byte stream into frames of exactly `frame_bytes`."""

    def __init__(self, frame_bytes: int = FRAME_BYTES) -> None:
        if frame_bytes <= 0 or frame_bytes % BYTES_PER_SAMPLE:
            raise AudioError("frame_bytes must be a positive multiple of 2")
        self._frame_bytes = frame_bytes
        self._buffer = bytearray()

    @property
    def pending_bytes(self) -> int:
        return len(self._buffer)

    def push(self, pcm: bytes) -> Iterator[bytes]:
        """Add bytes; yield every complete frame now available."""
        self._buffer.extend(pcm)
        while len(self._buffer) >= self._frame_bytes:
            frame = bytes(self._buffer[: self._frame_bytes])
            del self._buffer[: self._frame_bytes]
            yield frame

    def flush(self) -> bytes | None:
        """Return the remainder zero-padded to a full frame, or None if nothing is pending."""
        if not self._buffer:
            return None
        frame = bytes(self._buffer) + bytes(self._frame_bytes - len(self._buffer))
        self._buffer.clear()
        return frame


def write_wav(path: str | Path, pcm: bytes, sample_rate: int) -> Path:
    """Write mono Int16 LE PCM as a standard 16-bit WAV file. Blocking."""
    if len(pcm) % BYTES_PER_SAMPLE:
        raise AudioError("PCM16 byte length must be even")
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(path), np.frombuffer(pcm, dtype="<i2"), sample_rate, subtype="PCM_16", format="WAV")
    return path


def peak_dbfs(pcm: bytes) -> float:
    samples = pcm16_to_float(pcm)
    peak = float(np.max(np.abs(samples))) if samples.size else 0.0
    return float("-inf") if peak == 0 else 20 * float(np.log10(peak))

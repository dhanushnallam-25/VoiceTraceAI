from __future__ import annotations

import numpy as np
import pytest
import soundfile as sf

from backend.audio_processor import (
    FRAME_BYTES,
    AudioError,
    PcmFramer,
    float_to_pcm16,
    load_audio_file,
    pcm16_to_float,
    resample,
    rms_dbfs,
    silence,
    to_mono,
)


def tone(freq: float, rate: int, seconds: float = 1.0, amp: float = 0.5) -> np.ndarray:
    t = np.arange(int(rate * seconds)) / rate
    return (amp * np.sin(2 * np.pi * freq * t)).astype(np.float32)


def dominant_freq(samples: np.ndarray, rate: int) -> float:
    spectrum = np.abs(np.fft.rfft(samples * np.hanning(samples.size)))
    return float(np.fft.rfftfreq(samples.size, 1 / rate)[spectrum.argmax()])


def test_frame_constants_match_prisma_docs():
    assert FRAME_BYTES == 1024


def test_resample_48k_to_16k_preserves_length_and_pitch():
    out = resample(tone(440, 48_000), 48_000, 16_000)
    assert out.size == 16_000
    assert abs(dominant_freq(out, 16_000) - 440) < 2
    # level preserved to within 0.5 dB away from the filter edges
    assert abs(np.sqrt(np.mean(out[2000:-2000] ** 2)) - 0.5 / np.sqrt(2)) < 0.02


def test_resample_removes_content_above_new_nyquist():
    # 12 kHz is above the 8 kHz Nyquist of 16 kHz audio; unfiltered it would alias to 4 kHz.
    out = resample(tone(12_000, 48_000), 48_000, 16_000)
    assert np.sqrt(np.mean(out[2000:-2000] ** 2)) < 0.01


def test_resample_same_rate_and_upsample():
    x = tone(300, 16_000)
    assert np.allclose(resample(x, 16_000, 16_000), x)
    up = resample(tone(300, 8_000), 8_000, 16_000)
    assert up.size == 16_000 and abs(dominant_freq(up, 16_000) - 300) < 2


def test_pcm16_conversion_clips_and_round_trips():
    pcm = float_to_pcm16(np.array([0.0, 1.0, -1.0, 2.0, -2.0, 0.5]))
    ints = np.frombuffer(pcm, dtype="<i2")
    assert ints.tolist() == [0, 32767, -32767, 32767, -32767, 16384]
    assert np.allclose(pcm16_to_float(pcm)[[0, 5]], [0.0, 0.5], atol=1e-3)
    with pytest.raises(AudioError):
        pcm16_to_float(b"\x00")


def test_to_mono_averages_channels():
    stereo = np.stack([np.ones(4), -np.ones(4)], axis=1)
    assert np.allclose(to_mono(stereo), 0)


def test_framer_emits_exact_frames_and_pads_tail():
    framer = PcmFramer()
    frames = list(framer.push(b"\x01" * 700)) + list(framer.push(b"\x01" * 1500))
    assert [len(f) for f in frames] == [1024, 1024]
    assert framer.pending_bytes == 152
    tail = framer.flush()
    assert tail is not None and len(tail) == 1024 and tail[152:] == bytes(872)
    assert framer.flush() is None


def test_silence_and_level():
    assert len(silence(1.0)) == 32_000
    assert rms_dbfs(silence(0.1)) == float("-inf")
    assert -10 < rms_dbfs(float_to_pcm16(tone(440, 16_000))) < -8  # 0.5 amp sine ≈ -9 dBFS


def test_load_audio_file_converts_stereo_44k_wav(tmp_path):
    path = tmp_path / "clip.wav"
    left = tone(440, 44_100, seconds=0.5)
    sf.write(path, np.stack([left, left], axis=1), 44_100, subtype="PCM_16")
    audio = load_audio_file(path)
    assert (audio.sample_rate, audio.source_sample_rate, audio.source_channels) == (16_000, 44_100, 2)
    assert audio.num_samples == 8_000 and abs(audio.duration_s - 0.5) < 1e-6
    assert abs(dominant_freq(pcm16_to_float(audio.pcm), 16_000) - 440) < 4


def test_load_audio_file_errors(tmp_path):
    with pytest.raises(AudioError, match="not found"):
        load_audio_file(tmp_path / "missing.wav")
    bad = tmp_path / "bad.wav"
    bad.write_bytes(b"not audio")
    with pytest.raises(AudioError, match="could not decode"):
        load_audio_file(bad)

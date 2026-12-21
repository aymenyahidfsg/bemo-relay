#!/usr/bin/env python3
"""Apply BEMO's chip character to a cloud TTS line, with the offline code.

The offline library, the auditions and the online replies must sound the same,
so this module does not re-implement anything: it calls the project modules
`scripts/voice/bemo_voice.py` (postprocess: trim + loudnorm + 22050 Hz) and
`scripts/voice/bemo_robot.py` (chip DSP), exactly as the offline generator does.

Result: mono PCM S16LE, 22,050 Hz — the same format as
`artifacts/voice/library`. The device/simulator already accepts mono 16-bit
WAV from 8 to 48 kHz and resamples to 22050 Hz itself, so no device change is
needed.
"""
import os
import pathlib
import struct
import subprocess
import sys
import tempfile
import time
import wave

HERE = pathlib.Path(__file__).resolve().parent
VOICE_DIR = HERE.parent / "voice"

# Repo layout: scripts/voice holds the DSP. Flat image layout: /app has all files.
try:
    import bemo_voice
except ImportError:  # pragma: no cover - host layout
    sys.path.insert(0, str(VOICE_DIR))
    import bemo_voice

CHARACTER = "chip"          # BEMO's active character (see bemo_robot.PRESETS)
SAMPLE_RATE = bemo_voice.SAMPLE_RATE


def enabled() -> bool:
    """BEMO_CLOUD_CHIP=0 disables the filter (escape hatch, keeps raw TTS)."""
    return os.environ.get("BEMO_CLOUD_CHIP", "1").strip() != "0"


def to_wav_22050(raw_bytes: bytes) -> bytes:
    """Decode any base TTS audio to mono PCM S16LE 22,050 Hz, no chip."""
    with tempfile.TemporaryDirectory(prefix="bemo_conv_") as td:
        src = pathlib.Path(td) / "in.bin"
        dst = pathlib.Path(td) / "out.wav"
        src.write_bytes(raw_bytes)
        subprocess.run([bemo_voice.FFMPEG, "-y", "-v", "error", "-i", str(src),
                        "-ac", "1", "-ar", str(SAMPLE_RATE), "-c:a", "pcm_s16le", str(dst)],
                       check=True, capture_output=True)
        return dst.read_bytes()


def wav_duration_ms(wav_bytes: bytes) -> float:
    """Duration of a PCM WAV blob in milliseconds (44-byte header assumed)."""
    if len(wav_bytes) < 44:
        return 0.0
    rate = struct.unpack("<I", wav_bytes[24:28])[0]
    bits = struct.unpack("<H", wav_bytes[34:36])[0]
    chans = struct.unpack("<H", wav_bytes[22:24])[0]
    frame = max(1, (bits // 8) * max(1, chans))
    return round((len(wav_bytes) - 44) / float(max(1, rate)) / frame * 1000.0, 1)


def apply_chip(wav_bytes: bytes, lang: str = "ar") -> tuple:
    """Return (chip_wav_bytes, info). Raises on any DSP/ffmpeg problem."""
    t0 = time.time()
    with tempfile.TemporaryDirectory(prefix="bemo_chip_") as td:
        src = pathlib.Path(td) / "base.wav"
        dst = pathlib.Path(td) / "chip.wav"
        src.write_bytes(wav_bytes)
        # measure=False skips the two informational F0 estimates (latency only;
        # the audio bytes stay identical, see cloud/check_chip_parity.py).
        info = bemo_voice.postprocess(src, dst, trim=True, character=CHARACTER,
                                      lang=lang if lang in ("ar", "en") else "ar",
                                      measure=False)
        out = dst.read_bytes()
    info = dict(info)
    info["filter"] = CHARACTER
    info["filter_ms"] = round((time.time() - t0) * 1000.0, 1)
    info["audio_bytes"] = len(out)
    info["sample_rate_hz"] = SAMPLE_RATE
    return out, info

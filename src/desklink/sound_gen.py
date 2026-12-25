"""Pure-Python in-memory WAV sound generator for built-in notification presets."""
from __future__ import annotations

import io
import math
import struct
import wave

SAMPLE_RATE = 44100


def _synth_notes(notes: list[tuple[float, float, float]], volume: float = 0.45) -> bytes:
    """Synthesize a list of (freq_hz, duration_s, gap_after_s) into 16-bit mono PCM WAV bytes."""
    frames = bytearray()
    max_amp = int(32767 * max(0.05, min(1.0, volume)))

    for freq, dur, gap in notes:
        n_samples = int(SAMPLE_RATE * dur)
        attack = max(1, int(SAMPLE_RATE * 0.012))
        release = max(1, int(SAMPLE_RATE * 0.04))
        for i in range(n_samples):
            env = 1.0
            if i < attack:
                env = i / attack
            elif i > n_samples - release:
                env = max(0.0, (n_samples - i) / release)
            # Soft sine + subtle 2nd harmonic for pleasant chime timbre
            t = i / SAMPLE_RATE
            val = math.sin(2.0 * math.pi * freq * t) * 0.85 + math.sin(4.0 * math.pi * freq * t) * 0.15
            sample = int(max(-32767, min(32767, val * env * max_amp)))
            frames.extend(struct.pack("<h", sample))
        if gap > 0:
            frames.extend(b"\x00\x00" * int(SAMPLE_RATE * gap))

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(bytes(frames))
    return buf.getvalue()


_PRESET_CACHE: dict[str, bytes] = {}

_PRESET_NOTES: dict[str, tuple[list[tuple[float, float, float]], float]] = {
    "default": ([(587.33, 0.11, 0.03), (880.00, 0.18, 0.0)], 0.42),
    "chime": ([(523.25, 0.12, 0.02), (659.25, 0.12, 0.02), (783.99, 0.24, 0.0)], 0.45),
    "ding": ([(1046.50, 0.26, 0.0)], 0.40),
    "beep": ([(880.00, 0.14, 0.0)], 0.45),
    "alarm": (
        [
            (987.77, 0.14, 0.06),
            (1318.51, 0.14, 0.08),
            (987.77, 0.14, 0.06),
            (1318.51, 0.18, 0.0),
        ],
        0.55,
    ),
}


def get_preset_wav(name: str) -> bytes | None:
    """Return WAV bytes for a known preset name, or None if not a preset."""
    key = (name or "").strip().lower()
    if key in ("none", "off", "silent", ""):
        return None
    if key not in _PRESET_NOTES:
        return None
    if key not in _PRESET_CACHE:
        notes, vol = _PRESET_NOTES[key]
        _PRESET_CACHE[key] = _synth_notes(notes, volume=vol)
    return _PRESET_CACHE[key]

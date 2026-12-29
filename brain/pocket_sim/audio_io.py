"""Audio in and out of the simulator: WAV files as a microphone, WAV files
(or a sound card, optionally) as the speaker."""

from __future__ import annotations

import contextlib
import struct
import wave
from pathlib import Path
from typing import Iterator

import numpy as np

from pocket_brain.protocol import audio as A
from pocket_brain.protocol import limits as L


def load_wav_16k(path: str | Path) -> bytes:
    """Read any PCM WAV, return 16 kHz mono PCM16 bytes."""
    with wave.open(str(path), "rb") as w:
        channels, width, rate, frames = w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()
        raw = w.readframes(frames)
    if width == 2:
        samples = np.frombuffer(raw, dtype="<i2").astype(np.float32)
    elif width == 1:
        samples = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) * 256.0
    elif width == 4:
        samples = np.frombuffer(raw, dtype="<i4").astype(np.float32) / 65536.0
    else:
        raise ValueError(f"unsupported sample width {width}")
    if channels > 1:
        samples = samples.reshape(-1, channels).mean(axis=1)
    if rate != L.SAMPLE_RATE and len(samples):
        n_out = int(round(len(samples) * L.SAMPLE_RATE / rate))
        src = np.arange(len(samples), dtype=np.float64)
        dst = np.linspace(0, len(samples) - 1, n_out, dtype=np.float64)
        samples = np.interp(dst, src, samples)
    return np.clip(np.rint(samples), -32768, 32767).astype("<i2").tobytes()


def write_wav_16k(path: str | Path, pcm: bytes) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(L.SAMPLE_RATE)
        w.writeframes(pcm)


def frames_20ms(pcm: bytes) -> Iterator[bytes]:
    """Yield 20 ms frames, padding the last one with silence."""
    size = L.MIC_FRAME_SAMPLES * L.BYTES_PER_SAMPLE
    for start in range(0, len(pcm), size):
        frame = pcm[start:start + size]
        if len(frame) < size:
            frame = frame + b"\x00" * (size - len(frame))
        yield frame


def tone(seconds: float, hz: float = 440.0, amplitude: float = 0.3) -> bytes:
    n = int(L.SAMPLE_RATE * seconds)
    t = np.arange(n) / L.SAMPLE_RATE
    return (np.sin(2 * np.pi * hz * t) * amplitude * 32767).astype("<i2").tobytes()


class SpeakerSink:
    """Collects decoded speaker audio per stream and writes a WAV per stream
    when it ends. ``play`` optionally feeds a sound card through
    ``sounddevice`` (only if installed and requested)."""

    def __init__(self, out_dir: str | Path = "sim_out", live: bool = False) -> None:
        self.out_dir = Path(out_dir)
        self.buffers: dict[int, bytearray] = {}
        self.files: list[Path] = []
        self._stream = None
        if live:
            try:
                import sounddevice as sd  # type: ignore[import-not-found]

                self._stream = sd.RawOutputStream(samplerate=L.SAMPLE_RATE, channels=1, dtype="int16")
                self._stream.start()
            except Exception as exc:  # pragma: no cover - hardware dependent
                print(f"sounddevice unavailable ({exc}); writing WAV files instead")
                self._stream = None

    def on_payload(self, header: A.AudioHeader, payload: bytes) -> None:
        with contextlib.suppress(Exception):
            pcm = A.decode_from(header.fmt, payload)
            self.buffers.setdefault(header.stream, bytearray()).extend(pcm)
            if self._stream is not None:
                self._stream.write(pcm)

    def finish(self, stream: int) -> Path | None:
        buf = self.buffers.pop(stream, None)
        if not buf:
            return None
        path = self.out_dir / f"{stream}.wav"
        write_wav_16k(path, bytes(buf))
        self.files.append(path)
        return path

    def finish_all(self) -> list[Path]:
        return [p for s in list(self.buffers) if (p := self.finish(s)) is not None]

    def close(self) -> None:
        self.finish_all()
        if self._stream is not None:
            with contextlib.suppress(Exception):
                self._stream.stop()
                self._stream.close()

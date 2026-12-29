"""Text-to-speech: text in, 16 kHz PCM16 chunks out as they are produced.

``PiperTTS`` runs the piper command line tool. One process is spawned
ahead of time and waits on stdin; a sentence is written, stdin is closed,
and stdout is read incrementally (resampled from the voice's rate), so
pacing can start before the sentence has finished synthesising. The next
process is spawned as soon as one is used. Cancelling a synthesis kills
its process.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable, Protocol

import numpy as np

from ..protocol import limits as L

log = logging.getLogger(__name__)


class TextToSpeech(Protocol):
    name: str

    def synthesize(self, text: str) -> AsyncIterator[bytes]: ...


class NullTTS:
    """No synthesis configured: nothing is spoken."""

    name = "none"

    async def synthesize(self, text: str) -> AsyncIterator[bytes]:
        return
        yield b""  # pragma: no cover


class Resampler:
    """Linear resampler that keeps its phase across chunks."""

    def __init__(self, src_rate: int, dst_rate: int) -> None:
        self.src_rate = src_rate
        self.dst_rate = dst_rate
        self._carry = np.zeros(0, dtype=np.float32)
        self._pos = 0.0

    def process(self, pcm: bytes) -> bytes:
        if self.src_rate == self.dst_rate:
            return pcm
        if len(pcm) % 2:
            pcm = pcm[:-1]
        samples = np.concatenate([self._carry, np.frombuffer(pcm, dtype="<i2").astype(np.float32)])
        if len(samples) < 2:
            self._carry = samples
            return b""
        step = self.src_rate / self.dst_rate
        positions = np.arange(self._pos, len(samples) - 1, step)
        if not len(positions):
            self._carry = samples
            return b""
        out = np.interp(positions, np.arange(len(samples)), samples)
        last = positions[-1] + step
        consumed = min(int(np.floor(last)), len(samples))   # step > 2 can jump past the buffer
        self._pos = last - consumed                           # may be >= 1 with an empty carry; arange handles it
        self._carry = samples[consumed:]
        return np.clip(np.rint(out), -32768, 32767).astype("<i2").tobytes()

    def flush(self) -> bytes:
        if self.src_rate == self.dst_rate or len(self._carry) < 1:
            return b""
        tail = np.append(self._carry, self._carry[-1])
        step = self.src_rate / self.dst_rate
        positions = np.arange(self._pos, len(tail) - 1, step)
        self._carry = np.zeros(0, dtype=np.float32)
        self._pos = 0.0
        if not len(positions):
            return b""
        out = np.interp(positions, np.arange(len(tail)), tail)
        return np.clip(np.rint(out), -32768, 32767).astype("<i2").tobytes()


class Process(Protocol):
    """The part of ``asyncio.subprocess.Process`` the synthesiser uses
    (``stderr`` is optional: read when present)."""

    stdin: Any
    stdout: Any

    def kill(self) -> None: ...

    async def wait(self) -> int: ...


STDERR_KEEP = 500          # characters of piper's stderr kept for the log line


Spawn = Callable[[], Awaitable[Process]]


def read_voice_sample_rate(model_path: str | Path, default: int = 22050) -> int:
    cfg = Path(str(model_path) + ".json")
    if cfg.is_file():
        with contextlib.suppress(KeyError, ValueError, json.JSONDecodeError, OSError):
            return int(json.loads(cfg.read_text(encoding="utf-8"))["audio"]["sample_rate"])
    return default


class PiperTTS:
    name = "piper"

    def __init__(self, bin_path: str, model_path: str, target_rate: int = L.SAMPLE_RATE, *,
                 spawn: Spawn | None = None, source_rate: int | None = None, prespawn: bool = True,
                 read_size: int = 8192) -> None:
        if not model_path:
            raise ValueError("PIPER_MODEL must point at a .onnx voice file")
        if not Path(model_path).is_file():
            log.warning("PIPER_MODEL %s is not a file; every synthesis will fail", model_path)
        self.bin_path = bin_path or "piper"
        self.model_path = model_path
        self.target_rate = target_rate
        self.source_rate = source_rate or read_voice_sample_rate(model_path)
        self._spawn = spawn or self._spawn_piper
        self._prespawn = prespawn
        self._read_size = read_size
        self._ready: asyncio.Task[Process] | None = None
        self.synthesised = 0

    async def _spawn_piper(self) -> Process:
        return await asyncio.create_subprocess_exec(
            self.bin_path, "--model", self.model_path, "--output-raw",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )

    def _prepare(self) -> None:
        if self._prespawn and (self._ready is None or self._ready.done() and self._ready.cancelled()):
            self._ready = asyncio.create_task(self._spawn())

    async def warm_up(self) -> None:
        self._prepare()

    async def _take_process(self) -> Process:
        task = self._ready
        self._ready = None
        if task is not None:
            try:
                return await task
            except Exception:
                log.exception("pre-spawned piper failed; spawning again")
        return await self._spawn()

    async def synthesize(self, text: str) -> AsyncIterator[bytes]:
        text = " ".join(text.split())
        if not text:
            return
        proc = await self._take_process()
        self._prepare()                           # the next one starts loading now
        stderr = getattr(proc, "stderr", None)
        # Drain stderr concurrently so a chatty piper can never block on a full pipe.
        err_task = asyncio.create_task(stderr.read()) if stderr is not None else None
        resampler = Resampler(self.source_rate, self.target_rate)
        produced = 0
        finished = False
        try:
            proc.stdin.write((text + "\n").encode("utf-8"))
            with contextlib.suppress(Exception):
                await proc.stdin.drain()
            proc.stdin.close()
            while True:
                data = await proc.stdout.read(self._read_size)
                if not data:
                    break
                produced += len(data)
                out = resampler.process(data)
                if out:
                    yield out
            tail = resampler.flush()
            if tail:
                yield tail
            finished = True
            if produced:
                self.synthesised += 1
        finally:
            with contextlib.suppress(Exception):
                proc.kill()
            rc: int | None = None
            with contextlib.suppress(Exception):
                rc = await asyncio.wait_for(proc.wait(), 2.0)
            err = b""
            if err_task is not None:
                try:
                    err = await asyncio.wait_for(err_task, 1.0)
                except Exception:
                    err_task.cancel()
            if finished and not produced:
                # A missing or corrupt voice, a missing DLL: piper exits at
                # once with nothing on stdout; say so instead of going quiet.
                log.warning("piper produced no audio for %r (exit=%s, model=%s): %s", text[:60], rc,
                            self.model_path, err.decode("utf-8", "replace").strip()[-STDERR_KEEP:]
                            or "no stderr output")

    async def close(self) -> None:
        task, self._ready = self._ready, None
        if task is None:
            return
        if not task.done():
            task.cancel()
            with contextlib.suppress(BaseException):
                await task
            return
        with contextlib.suppress(Exception):
            proc = task.result()
            proc.kill()
            await asyncio.wait_for(proc.wait(), 2.0)


class SilenceTTS:
    """Development provider (``TTS_PROVIDER=silence``): ``ms_per_word`` of
    silence per word, produced instantly in 40 ms pieces. Exercises the
    whole playback path (pacing, reports, interruption) without a voice."""

    name = "silence"

    def __init__(self, ms_per_word: int = 120, rate: int = L.SAMPLE_RATE) -> None:
        self.ms_per_word = ms_per_word
        self.rate = rate

    async def synthesize(self, text: str) -> AsyncIterator[bytes]:
        words = max(1, len(text.split()))
        total = self.rate * L.BYTES_PER_SAMPLE * words * self.ms_per_word // 1000
        piece = self.rate * L.BYTES_PER_SAMPLE * 40 // 1000
        sent = 0
        while sent < total:
            n = min(piece, total - sent)
            yield b"\x00" * n
            sent += n
            await asyncio.sleep(0)


__all__ = ["TextToSpeech", "NullTTS", "SilenceTTS", "PiperTTS", "Resampler", "read_voice_sample_rate"]

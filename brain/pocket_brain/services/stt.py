"""Speech-to-text.

A ``SttStream`` takes 16 kHz PCM16 frames as they arrive. A ``Segmenter``
closes a segment after a pause once it holds enough speech, after a long
pause regardless, or at a maximum length; closed segments are transcribed
one at a time in a worker thread while the user is still talking, so
``finish()`` only has to transcribe the open tail. Silence never reaches
the model: an RMS gate and a minimum segment length drop it (whisper
hallucinates on silence).

``WhisperSTT`` is the generic streaming implementation around any
``transcribe_fn(pcm) -> str``; ``FasterWhisperSTT`` builds that function
from faster-whisper (CPU int8 by default). ``NullSTT`` transcribes nothing.
"""

from __future__ import annotations

import asyncio
import logging
import math
from typing import AsyncIterator, Callable, ClassVar, Protocol

import numpy as np

from ..protocol import limits as L
from ..util.aio import cancelling

log = logging.getLogger(__name__)

TranscribeFn = Callable[[bytes], str]


class SttStream(Protocol):
    #: Every segment text produced so far, in order; the tail included after ``finish()``.
    texts: list[str]

    def feed(self, pcm: bytes) -> None: ...

    def segments(self) -> AsyncIterator[str]: ...

    async def finish(self) -> str: ...

    async def abort(self) -> None: ...


class SpeechToText(Protocol):
    name: str

    def open(self) -> SttStream: ...

    async def transcribe(self, pcm: bytes) -> str: ...


# -------------------------------------------------------------- helpers

def rms_level(pcm: bytes) -> float:
    """Root-mean-square level of PCM16 in 0..1."""
    if len(pcm) < 2:
        return 0.0
    samples = np.frombuffer(pcm[:len(pcm) - len(pcm) % 2], dtype="<i2").astype(np.float32) / 32768.0
    if not len(samples):
        return 0.0
    return float(math.sqrt(float(np.mean(samples * samples))))


class Segmenter:
    """Cuts a stream of frames into speech segments.

    Rules: a segment starts with the first frame above the gate (with up to
    ``preroll_ms`` of the preceding silence kept so word onsets survive).
    It closes after ``silence_ms`` of trailing silence once it holds at
    least ``min_speech_ms`` of speech (so ordinary breaths do not split a
    sentence), after ``long_silence_ms`` of trailing silence regardless
    (dropped if it holds less than ``min_segment_ms`` of speech), or when
    it reaches ``max_ms``. Pure silence is never emitted. ``flush()``
    returns the open tail if it holds at least ``min_tail_ms`` of speech:
    the user ended the capture deliberately, so a one-word answer counts.
    """

    def __init__(self, *, gate: float = 0.012, silence_ms: int = 500, min_speech_ms: int = 1000,
                 max_ms: int = 20000, min_segment_ms: int = 300, min_tail_ms: int = 120,
                 long_silence_ms: int = 1500, preroll_ms: int = 200, rate: int = L.SAMPLE_RATE) -> None:
        self.gate = gate
        self.silence_ms = silence_ms
        self.min_speech_ms = min_speech_ms
        self.max_ms = max_ms
        self.min_segment_ms = min_segment_ms
        self.min_tail_ms = min_tail_ms
        self.long_silence_ms = max(long_silence_ms, silence_ms)
        self.preroll_ms = preroll_ms
        self.rate = rate
        self._buf = bytearray()
        self._preroll = bytearray()
        self._speech_ms = 0.0
        self._trailing_silence_ms = 0.0
        self.closed: int = 0

    def _ms(self, pcm: bytes) -> float:
        return len(pcm) * 1000.0 / (self.rate * L.BYTES_PER_SAMPLE)

    @property
    def open_ms(self) -> float:
        return self._ms(bytes(self._buf))

    @property
    def open_speech_ms(self) -> float:
        return self._speech_ms

    def feed(self, pcm: bytes) -> list[bytes]:
        """Return the segments that closed with this frame (usually none)."""
        out: list[bytes] = []
        if not pcm:
            return out
        frame_ms = self._ms(pcm)
        loud = rms_level(pcm) >= self.gate
        if not self._buf:
            if not loud:
                self._preroll += pcm
                keep = int(self.preroll_ms * self.rate * L.BYTES_PER_SAMPLE / 1000)
                if len(self._preroll) > keep:
                    del self._preroll[:len(self._preroll) - keep]
                return out
            self._buf += self._preroll
            self._preroll.clear()
        self._buf += pcm
        if loud:
            self._speech_ms += frame_ms
            self._trailing_silence_ms = 0.0
        else:
            self._trailing_silence_ms += frame_ms
        if (self._trailing_silence_ms >= self.silence_ms and self._speech_ms >= self.min_speech_ms) \
                or self._trailing_silence_ms >= self.long_silence_ms \
                or self.open_ms >= self.max_ms:
            seg = self._close()
            if seg:
                out.append(seg)
        return out

    def _close(self, floor_ms: float | None = None) -> bytes:
        seg = bytes(self._buf)
        speech = self._speech_ms
        self._buf.clear()
        self._speech_ms = 0.0
        self._trailing_silence_ms = 0.0
        if speech < (self.min_segment_ms if floor_ms is None else floor_ms):
            return b""
        self.closed += 1
        return seg

    def flush(self) -> bytes:
        """The open tail. The user ended the capture deliberately, so only a
        tail with less than ``min_tail_ms`` of speech (a click, a breath) is
        dropped."""
        return self._close(self.min_tail_ms)

    def reset(self) -> None:
        self._buf.clear()
        self._preroll.clear()
        self._speech_ms = 0.0
        self._trailing_silence_ms = 0.0


# ----------------------------------------------------------- streaming

class WhisperStream:
    """Streaming session over a blocking ``transcribe_fn`` run in a thread.

    The stream owns the worker task that transcribes closed segments:
    ``finish()`` and ``abort()`` leave it finished (cancelled and awaited
    when the caller is cancelled under them), a closed stream never starts
    a new worker (a ``segments()`` consumer that arrives late returns at
    once), and every running worker is held in ``WhisperStream.live`` so
    none can be garbage-collected while pending, which is what asyncio's
    "Task was destroyed but it is pending" means.
    """

    #: Worker tasks that have not finished (strong references; diagnostics).
    live: ClassVar[set[asyncio.Task[None]]] = set()

    def __init__(self, transcribe_fn: TranscribeFn, segmenter: Segmenter | None = None) -> None:
        self._fn = transcribe_fn
        self.segmenter = segmenter or Segmenter()
        self._queue: asyncio.Queue[bytes | None] = asyncio.Queue()
        self._texts: asyncio.Queue[str | None] = asyncio.Queue()
        self.texts: list[str] = []
        self._worker: asyncio.Task[None] | None = None
        self._closed = False                  # finish() or abort() was called
        self.fed_ms = 0.0

    @property
    def closed(self) -> bool:
        return self._closed

    def _ensure_worker(self) -> None:
        """Start the worker, unless the stream is closed: a worker started
        after the close would wait for a segment or a sentinel that never
        comes."""
        if self._worker is None and not self._closed:
            self._worker = asyncio.create_task(self._run())
            WhisperStream.live.add(self._worker)
            self._worker.add_done_callback(WhisperStream.live.discard)

    async def _run(self) -> None:
        try:
            while True:
                seg = await self._queue.get()
                if seg is None:
                    break
                text = await self._transcribe(seg)
                if text:
                    self.texts.append(text)
                    self._texts.put_nowait(text)
        except asyncio.CancelledError:
            pass
        finally:
            self._texts.put_nowait(None)

    async def _transcribe(self, pcm: bytes) -> str:
        try:
            return (await asyncio.to_thread(self._fn, pcm)).strip()
        except Exception:
            log.exception("transcription failed")
            return ""

    def feed(self, pcm: bytes) -> None:
        if self._closed:
            return
        self._ensure_worker()
        self.fed_ms += self.segmenter._ms(pcm)
        for seg in self.segmenter.feed(pcm):
            self._queue.put_nowait(seg)

    async def segments(self) -> AsyncIterator[str]:
        """Completed segment texts, in order, until ``finish``/``abort``. On
        a stream that is already closed, whatever is left and then the end."""
        self._ensure_worker()
        while True:
            if self._closed and self._texts.empty() and (self._worker is None or self._worker.done()):
                return                            # nothing more will ever be queued
            text = await self._texts.get()
            if text is None:
                return
            yield text

    @staticmethod
    async def _end_worker(worker: asyncio.Task[None]) -> None:
        """Cancel the worker and wait until it is done. ``asyncio.wait``
        neither forwards the caller's cancellation into the worker nor
        raises the worker's own: only a fresh cancellation of the caller
        gets out of here, and the callers below re-raise their own pending
        one after the worker is gone."""
        if not worker.done():
            worker.cancel()
            await asyncio.wait({worker})

    async def finish(self) -> str:
        """Transcribe only the open tail, wait for queued segments, return the
        full text (segments plus tail, space-joined)."""
        if self._closed:
            return " ".join(t for t in self.texts if t)
        self._ensure_worker()                     # drains what feed() queued, then the sentinel ends it
        self._closed = True
        tail = self.segmenter.flush()
        self._queue.put_nowait(None)
        worker = self._worker
        assert worker is not None
        tail_text = ""
        try:
            if tail:
                tail_text = await self._transcribe(tail)
            # Never ``await worker`` directly: a cancel of the caller would be
            # forwarded into the worker, whose _run swallows it, and the
            # caller would resume as if nothing had happened.
            await asyncio.shield(worker)
        except asyncio.CancelledError:
            # Either we were cancelled (then the worker must not outlive this
            # call: nobody will read what it transcribes) or the worker was
            # cancelled under us by abort(). Both end with a finished worker;
            # only our own cancellation propagates.
            await self._end_worker(worker)
            if cancelling():
                raise
        if tail_text:
            self.texts.append(tail_text)
        return " ".join(t for t in self.texts if t)

    async def abort(self) -> None:
        """Drop the utterance: no more frames, no tail, the worker ended and
        awaited, any ``segments()`` consumer released."""
        self._closed = True
        self.segmenter.reset()
        self._texts.put_nowait(None)              # releases a consumer even if the worker never ran
        worker = self._worker
        if worker is not None:
            await self._end_worker(worker)


class WhisperSTT:
    """Streaming speech-to-text around any blocking transcription function."""

    name = "whisper"

    def __init__(self, transcribe_fn: TranscribeFn, *, segmenter_factory: Callable[[], Segmenter] | None = None) -> None:
        self._fn = transcribe_fn
        self._segmenter_factory = segmenter_factory or Segmenter

    def open(self) -> WhisperStream:
        return WhisperStream(self._fn, self._segmenter_factory())

    async def transcribe(self, pcm: bytes) -> str:
        if rms_level(pcm) < Segmenter().gate or len(pcm) < L.SAMPLE_RATE * L.BYTES_PER_SAMPLE * 0.3:
            return ""
        return (await asyncio.to_thread(self._fn, pcm)).strip()


class FasterWhisperSTT(WhisperSTT):
    """faster-whisper on this machine. The model loads at construction and a
    warm-up builds the VAD session and runs the model once, so backend
    problems surface at startup rather than on the first user turn."""

    name = "local"

    def __init__(self, model_size: str = "base", device: str = "cpu", *, warm_up: bool = True) -> None:
        from faster_whisper import WhisperModel  # optional dependency

        compute = "int8" if device == "cpu" else "float16"
        log.info("loading faster-whisper %s on %s", model_size, device)
        self.model = WhisperModel(model_size, device=device, compute_type=compute)
        super().__init__(self._transcribe_sync)
        if warm_up:
            zeros = b"\x00\x00" * L.SAMPLE_RATE
            self._transcribe_sync(zeros)                     # loads the Silero VAD session
            # Zeros fail the VAD, so the encoder never ran above: run it once
            # with the VAD off (a broken backend raises here, not on a turn).
            self._transcribe_sync(zeros, vad_filter=False)

    def _transcribe_sync(self, pcm: bytes, *, vad_filter: bool = True) -> str:
        audio = np.frombuffer(pcm[:len(pcm) - len(pcm) % 2], dtype="<i2").astype(np.float32) / 32768.0
        segments, _info = self.model.transcribe(audio, beam_size=1, vad_filter=vad_filter, language="en")
        return " ".join(seg.text.strip() for seg in segments).strip()


# ----------------------------------------------------------------- null

class _NullStream:
    def __init__(self) -> None:
        self.bytes = 0
        self.texts: list[str] = []

    def feed(self, pcm: bytes) -> None:
        self.bytes += len(pcm)

    async def segments(self) -> AsyncIterator[str]:
        return
        yield ""  # pragma: no cover

    async def finish(self) -> str:
        return ""

    async def abort(self) -> None:
        return None


class NullSTT:
    """No transcription configured: every utterance is empty."""

    name = "none"

    def open(self) -> _NullStream:
        return _NullStream()

    async def transcribe(self, pcm: bytes) -> str:
        return ""


class _ScriptedStream:
    """Returns the scripted text once ``min_frames`` frames were fed; no
    live segments."""

    def __init__(self, text: str, min_frames: int) -> None:
        self.text = text
        self.min_frames = min_frames
        self.frames = 0
        self.finished = False
        self.texts: list[str] = []
        self._q: asyncio.Queue[None] = asyncio.Queue()

    def feed(self, pcm: bytes) -> None:
        if not self.finished:
            self.frames += 1

    async def segments(self) -> AsyncIterator[str]:
        await self._q.get()
        return
        yield ""  # pragma: no cover

    async def finish(self) -> str:
        if not self.finished:
            self.finished = True
            if self.frames >= self.min_frames:
                self.texts.append(self.text)
            self._q.put_nowait(None)
        return " ".join(self.texts)

    async def abort(self) -> None:
        self.finished = True
        self._q.put_nowait(None)


class ScriptedSTT:
    """Development provider (``STT_PROVIDER=scripted``): every capture that
    holds at least ``min_frames`` frames transcribes to the same text. Lets
    the whole voice pipeline run offline, in the simulator and in soaks."""

    name = "scripted"

    def __init__(self, text: str = "What time is it", min_frames: int = 5) -> None:
        self.text = text
        self.min_frames = min_frames

    def open(self) -> _ScriptedStream:
        return _ScriptedStream(self.text, self.min_frames)

    async def transcribe(self, pcm: bytes) -> str:
        return self.text if len(pcm) >= self.min_frames * L.MIC_FRAME_SAMPLES * L.BYTES_PER_SAMPLE else ""


__all__ = ["SpeechToText", "SttStream", "Segmenter", "WhisperStream", "WhisperSTT", "FasterWhisperSTT",
           "NullSTT", "ScriptedSTT", "rms_level"]

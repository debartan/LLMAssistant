"""Speaker side: pacing of audio to the device and the Speaker pipeline.

``PlaybackStream`` implements the pacing rule of PROTOCOL.md section 6: the
first ``preroll_ms + ahead_ms`` of audio leaves at once, then the brain
stays ``ahead_ms`` ahead of the device's play position, which the device's
``ev.audio`` reports correct. An underrun grows ``ahead_ms``.

``Speaker`` turns PCM or synthesised sentences into paced streams and
handles interruption: ``say``/``say_stream`` synthesise one sentence ahead
of the pacing so text-to-speech time overlaps playback, ``stop`` sends one
``audio.stop`` and kills the synthesis.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import TYPE_CHECKING, Any, AsyncIterator, Awaitable, Callable, Iterable

from .clock import Clock
from .protocol import audio as A
from .protocol import limits as L
from .protocol import messages as M
from .util.aio import join

if TYPE_CHECKING:
    from .services.tts import TextToSpeech

log = logging.getLogger(__name__)

SendJson = Callable[[M.Message], Awaitable[None]]
SendAudio = Callable[[bytes], Awaitable[None]]


class PlaybackStream:
    """One ``audio.play`` ... ``audio.end`` stream, paced."""

    def __init__(self, send_json: SendJson, send_audio: SendAudio, clock: Clock, *, stream: int,
                 fmt: str = "pcm16", rate: int = L.SAMPLE_RATE, chunk_ms: int = L.DEFAULT_CHUNK_MS,
                 preroll_ms: int = L.DEFAULT_PREROLL_MS, ahead_ms: int = L.DEFAULT_AHEAD_MS,
                 play_buf_ms: int = L.DEFAULT_PLAY_BUF_MS) -> None:
        self._send_json = send_json
        self._send_audio = send_audio
        self.clock = clock
        self.stream = stream
        self.fmt = fmt
        self.fmt_code = A.FORMAT_CODES[fmt]
        self.rate = rate
        self.chunk_ms = chunk_ms
        self.preroll_ms = preroll_ms
        self.play_buf_ms = play_buf_ms
        self.ahead_ms = float(min(ahead_ms, max(0, play_buf_ms - L.AHEAD_MARGIN_MS)))
        self.chunk_bytes = rate * L.BYTES_PER_SAMPLE * chunk_ms // 1000
        self._seq = A.SeqCounter()
        self._encoder = A.AdpcmEncoder()
        self._pending = bytearray()
        self.started = False
        self.ended = False
        self.stopped = False
        self.done = asyncio.Event()
        self.sent_ms = 0.0
        self.underruns = 0
        self._pos_base_ms = 0.0
        self._pos_base_mono: float | None = None
        self.reports = 0
        self.began_at: float | None = None      # clock seconds of audio.play
        self.done_at: float | None = None       # clock seconds of done/stopped/drained

    # -- position model

    def pos_ms(self, now: float | None = None) -> float:
        if self._pos_base_mono is None:
            return 0.0
        now = self.clock.monotonic() if now is None else now
        return max(0.0, self._pos_base_ms + (now - self._pos_base_mono) * 1000.0)

    def buffered_estimate_ms(self) -> float:
        return max(0.0, self.sent_ms - self.pos_ms())

    def on_report(self, state: str, played_ms: int, buffered_ms: int) -> None:
        self.reports += 1
        now = self.clock.monotonic()
        if state == "playing":
            self._pos_base_ms = float(played_ms)
            self._pos_base_mono = now
        elif state == "underrun":
            self.underruns += 1
            self.ahead_ms = min(self.ahead_ms * L.UNDERRUN_GROWTH, max(0, self.play_buf_ms - L.AHEAD_MARGIN_MS))
            self._pos_base_ms = float(played_ms)
            self._pos_base_mono = now
        elif state in ("done", "stopped"):
            self._mark_done()

    def _mark_done(self) -> None:
        if self.done_at is None:
            self.done_at = self.clock.monotonic()
        self.done.set()

    # -- sending

    async def _begin(self) -> None:
        self.started = True
        now = self.clock.monotonic()
        self.began_at = now
        self._pos_base_ms = 0.0
        self._pos_base_mono = now + self.preroll_ms / 1000.0
        await self._send_json(M.AudioPlay(stream=self.stream, fmt=self.fmt, rate=self.rate,
                                          preroll_ms=self.preroll_ms))

    async def send(self, pcm: bytes) -> None:
        """Queue PCM16; whole chunks are paced out, the remainder waits."""
        if self.stopped:
            return
        self._pending += pcm
        while len(self._pending) >= self.chunk_bytes and not self.stopped:
            chunk = bytes(self._pending[:self.chunk_bytes])
            del self._pending[:self.chunk_bytes]
            await self._send_chunk(chunk)

    async def _send_chunk(self, chunk: bytes) -> None:
        if not self.started:
            await self._begin()
        chunk_ms = A.pcm_duration_ms(chunk, self.rate)
        while not self.stopped:
            lead = self.sent_ms - self.pos_ms()
            if lead <= self.ahead_ms:
                break
            await self.clock.sleep((lead - self.ahead_ms) / 1000.0)
        if self.stopped:
            return
        payload = A.encode_for(self.fmt_code, chunk, self._encoder)
        await self._send_audio(A.pack_audio(self.fmt_code, self.stream, self._seq.take(self.stream), payload))
        self.sent_ms += chunk_ms

    async def end(self) -> None:
        """Flush the remainder, send ``audio.end`` and wait for the device."""
        if self.stopped or self.ended:
            return
        if self._pending:
            tail = bytes(self._pending)
            self._pending.clear()
            if len(tail) % 2:
                tail = tail[:-1]
            if tail:
                await self._send_chunk(tail)
        if not self.started:
            await self._begin()
        self.ended = True
        await self._send_json(M.AudioEnd(stream=self.stream))

    async def wait_done(self) -> None:
        """Done when the device says so, or when our model says it drained
        plus a grace period."""
        while not self.done.is_set() and not self.stopped:
            remaining = self.sent_ms - self.pos_ms()
            drained = remaining <= 0 and self.ended
            timeout = 0.5 if drained else min(0.25, max(0.02, remaining / 1000.0))
            waiter = asyncio.ensure_future(self.done.wait())
            sleeper = asyncio.ensure_future(self.clock.sleep(timeout))
            await asyncio.wait({waiter, sleeper}, return_when=asyncio.FIRST_COMPLETED)
            for task in (waiter, sleeper):
                if not task.done():
                    task.cancel()
                    try:
                        await task
                    except (asyncio.CancelledError, Exception):
                        pass
            if self.done.is_set():
                return
            if drained:
                self._mark_done()
                return

    async def stop(self) -> None:
        if self.stopped:
            return
        self.stopped = True
        self._pending.clear()
        if self.started:
            await self._send_json(M.AudioStop(stream=self.stream))
        self._mark_done()


SYNTH_QUEUE_CHUNKS = 8      # how far synthesis may run ahead of pacing


class Speaker:
    """Plays PCM or spoken sentences through paced streams; one stream at a
    time; ``stop()`` interrupts."""

    def __init__(self, send_json: SendJson, send_audio: SendAudio, clock: Clock, *,
                 next_stream: Callable[[], int], fmt: str = "pcm16", rate: int = L.SAMPLE_RATE,
                 chunk_ms: int = L.DEFAULT_CHUNK_MS, preroll_ms: int = L.DEFAULT_PREROLL_MS,
                 ahead_ms: int = L.DEFAULT_AHEAD_MS, play_buf_ms: int = L.DEFAULT_PLAY_BUF_MS,
                 tts: "TextToSpeech | None" = None) -> None:
        self._send_json = send_json
        self._send_audio = send_audio
        self.clock = clock
        self._next_stream = next_stream
        self.fmt, self.rate, self.chunk_ms = fmt, rate, chunk_ms
        self.preroll_ms, self.ahead_ms, self.play_buf_ms = preroll_ms, ahead_ms, play_buf_ms
        self.tts = tts
        self.current: PlaybackStream | None = None
        self._task: asyncio.Task[None] | None = None
        self._synth: asyncio.Task[None] | None = None
        self.spoken: list[str] = []

    def configure(self, *, fmt: str | None = None, rate: int | None = None, chunk_ms: int | None = None,
                  preroll_ms: int | None = None, ahead_ms: int | None = None,
                  play_buf_ms: int | None = None) -> None:
        for name, value in dict(fmt=fmt, rate=rate, chunk_ms=chunk_ms, preroll_ms=preroll_ms,
                                ahead_ms=ahead_ms, play_buf_ms=play_buf_ms).items():
            if value is not None:
                setattr(self, name, value)

    @property
    def playing(self) -> bool:
        return self.current is not None and not self.current.done.is_set()

    def _new_stream(self) -> PlaybackStream:
        return PlaybackStream(self._send_json, self._send_audio, self.clock, stream=self._next_stream(),
                              fmt=self.fmt, rate=self.rate, chunk_ms=self.chunk_ms, preroll_ms=self.preroll_ms,
                              ahead_ms=self.ahead_ms, play_buf_ms=self.play_buf_ms)

    async def play_chunks(self, chunks: AsyncIterator[bytes] | Iterable[bytes]) -> PlaybackStream:
        """Stream PCM16 pieces as they come; returns when ``audio.end`` was
        sent (not when playback finished: use ``wait_done``)."""
        await self.stop()
        stream = self._new_stream()
        self.current = stream
        try:
            if hasattr(chunks, "__aiter__"):
                async for piece in chunks:          # type: ignore[union-attr]
                    if stream.stopped:
                        break
                    await stream.send(piece)
            else:
                for piece in chunks:                # type: ignore[union-attr]
                    if stream.stopped:
                        break
                    await stream.send(piece)
            await stream.end()
        except asyncio.CancelledError:
            await stream.stop()
            raise
        return stream

    async def play_pcm(self, pcm: bytes) -> PlaybackStream:
        return await self.play_chunks([pcm])

    def play_pcm_background(self, pcm: bytes) -> asyncio.Task[PlaybackStream]:
        """Play without blocking the caller; the task ends when ``audio.end`` is sent."""
        return asyncio.create_task(self.play_pcm(pcm))

    async def wait_done(self) -> None:
        if self.current is not None:
            await self.current.wait_done()

    async def stop(self) -> None:
        """Interrupt: one ``audio.stop`` for the active stream and no more
        synthesis. Safe to call when nothing plays."""
        # Stop the stream first: that sets ``stopped`` before the consumer in
        # say_stream can wake up and send audio.end for the cancelled synthesis.
        current = self.current
        synth, self._synth = self._synth, None
        if current is not None and not current.done.is_set():
            await current.stop()
        if synth is not None and not synth.done():
            synth.cancel()
            await join(synth)                     # swallows its cancellation, not the caller's

    # -- spoken text

    async def say(self, text: str) -> PlaybackStream | None:
        async def one() -> AsyncIterator[str]:
            yield text
        return await self.say_stream(one())

    async def say_stream(self, sentences: AsyncIterator[str]) -> PlaybackStream | None:
        """Synthesise sentences as they arrive and pace the audio out, one
        sentence ahead of the pacing. Returns when ``audio.end`` was sent
        (``wait_done`` waits for the device), or None when nothing was
        spoken (no synthesiser, or only empty text)."""
        await self.stop()
        tts = self.tts
        if tts is None:
            async for _ in sentences:
                pass
            return None
        stream = self._new_stream()
        self.current = stream
        queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=SYNTH_QUEUE_CHUNKS)

        async def synth() -> None:
            async for sentence in sentences:
                sentence = sentence.strip()
                if not sentence:
                    continue
                self.spoken.append(sentence)
                async for pcm in tts.synthesize(sentence):
                    if pcm:
                        await queue.put(pcm)

        synth_task = asyncio.create_task(synth())
        self._synth = synth_task
        got_audio = False
        try:
            # The end of synthesis is the task finishing, not a sentinel in
            # the queue: a sentinel can be lost when the queue is full and
            # the consumer is held back by the pacing.
            while not stream.stopped:
                if queue.empty() and synth_task.done():
                    break
                getter = asyncio.ensure_future(queue.get())
                done, _ = await asyncio.wait({getter, synth_task}, return_when=asyncio.FIRST_COMPLETED)
                if getter not in done and queue.empty():
                    getter.cancel()
                    with contextlib.suppress(BaseException):
                        await getter
                    break
                pcm = await getter
                if pcm is None:
                    break
                got_audio = True
                await stream.send(pcm)
            if synth_task.done() and not synth_task.cancelled() and synth_task.exception() is not None:
                log.warning("synthesis failed after %s: %r", "some audio" if got_audio else "no audio",
                            synth_task.exception())
            if got_audio and not stream.stopped:
                await stream.end()
        except asyncio.CancelledError:
            if not stream.stopped and not stream.done.is_set():
                await stream.stop()
            raise
        finally:
            # Only this call's synthesis: a newer say_stream may own self._synth by now.
            if not synth_task.done():
                synth_task.cancel()
                with contextlib.suppress(BaseException):
                    await synth_task
            if self._synth is synth_task:
                self._synth = None
        if not got_audio:
            stream.stopped = True
            stream.done.set()
            if self.current is stream:
                self.current = None
            return None
        return stream

    def on_report(self, stream: int, state: str, played_ms: int, buffered_ms: int) -> None:
        current = self.current
        if current is not None and current.stream == stream:
            current.on_report(state, played_ms, buffered_ms)

    def reset(self) -> None:
        """The link went away: forget the stream without sending anything."""
        if self.current is not None:
            self.current.stopped = True
            self.current.done.set()
        self.current = None
        synth, self._synth = self._synth, None
        if synth is not None and not synth.done():
            synth.cancel()


__all__ = ["PlaybackStream", "Speaker"]

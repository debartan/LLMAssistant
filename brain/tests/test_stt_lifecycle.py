"""No speech-to-text worker outlives its stream, whatever closes it: a
consumer arriving after the close, a cancelled ``finish()``, a dropped
link mid-turn, the session's expiry. A worker left pending is what asyncio
reports as "Task was destroyed but it is pending" once the stream is
garbage-collected; the hardware run showed that line in the brain log.

The transcribe function here is a thread stub that blocks on an event, the
way faster-whisper blocks for a second on a long segment."""

from __future__ import annotations

import asyncio
import threading

import numpy as np
import pytest

from pocket_brain.clock import FakeClock, settle
from pocket_brain.protocol import audio as A
from pocket_brain.protocol import limits as L
from pocket_brain.services import Services
from pocket_brain.services.notes_store import NotesStore
from pocket_brain.services.stt import Segmenter, WhisperSTT, WhisperStream
from pocket_brain.session import SessionRegistry
from tests.conftest import FakeLLM, FakeTTS, Harness
from tests.test_apps_chat import advance, open_chat
from tests.test_apps_notes import open_notes, start_recording

SILENT = b"\x00\x00" * L.MIC_FRAME_SAMPLES


def loud(n: int) -> bytes:
    t = (np.arange(L.MIC_FRAME_SAMPLES) + n * L.MIC_FRAME_SAMPLES) / L.SAMPLE_RATE
    return (np.sin(2 * np.pi * 440.0 * t) * 0.3 * 32767).astype("<i2").tobytes()


# 500 ms of speech, a 200 ms pause that closes the segment, then an open tail
# of 200 ms: the worker is busy with the segment and finish() has a tail.
UTTERANCE = [loud(i) for i in range(25)] + [SILENT] * 10 + [loud(i) for i in range(10)]


class BlockingWhisper:
    """``transcribe_fn`` that blocks every call until ``release`` is set."""

    def __init__(self) -> None:
        self.release = threading.Event()
        self.calls = 0

    def __call__(self, pcm: bytes) -> str:
        self.calls += 1
        self.release.wait(5.0)
        return "late text"


def quick_segmenter() -> Segmenter:
    return Segmenter(silence_ms=200, min_speech_ms=400, preroll_ms=0)


async def spin(rounds: int = 60) -> None:
    for _ in range(rounds):
        await asyncio.sleep(0)


def voice_services(settings, clock: FakeClock, tmp_path, stt: WhisperSTT) -> Services:
    settings.notes_dir = str(tmp_path / "notes")
    return Services(settings=settings, stt=stt, tts=FakeTTS(), llm=FakeLLM(), clock=clock,
                    notes=NotesStore(settings.notes_dir))


# ---------------------------------------------------------------- stream

@pytest.mark.asyncio
async def test_segments_after_the_close_starts_no_worker():
    """The notes follower is spawned a tick after the stream is opened; an
    abort in that tick used to make its ``segments()`` start a worker that
    waited forever for a sentinel nobody would send."""
    stream = WhisperStream(lambda pcm: "never", quick_segmenter())
    await stream.abort()
    assert [s async for s in stream.segments()] == []        # returns, no hang
    assert stream._worker is None and not WhisperStream.live

    finished = WhisperStream(lambda pcm: "x", quick_segmenter())
    finished.feed(loud(0))                                   # a worker exists for this one
    assert await finished.finish() == ""                     # too short for a tail
    assert [s async for s in finished.segments()] == []
    assert not WhisperStream.live


@pytest.mark.asyncio
async def test_cancelled_finish_ends_its_worker_before_propagating():
    whisper = BlockingWhisper()
    stream = WhisperStream(whisper, quick_segmenter())
    for pcm in UTTERANCE:
        stream.feed(pcm)
    await asyncio.sleep(0.05)                                # the worker is in the thread on the segment
    worker = stream._worker
    assert worker is not None and not worker.done() and whisper.calls == 1
    finisher = asyncio.create_task(stream.finish())
    await asyncio.sleep(0.05)                                # the tail is in a second thread
    assert whisper.calls == 2
    finisher.cancel()
    with pytest.raises(asyncio.CancelledError):
        await finisher
    assert worker.done() and not WhisperStream.live
    assert stream.closed and [s async for s in stream.segments()] == []
    whisper.release.set()


@pytest.mark.asyncio
async def test_abort_from_a_cancelled_caller_still_awaits_the_worker():
    """Chat aborts its stream from an ``except CancelledError``: the abort
    must wait for the worker and then let the caller's cancellation go on."""
    whisper = BlockingWhisper()
    stream = WhisperStream(whisper, quick_segmenter())
    for pcm in UTTERANCE:
        stream.feed(pcm)
    await asyncio.sleep(0.05)
    worker = stream._worker
    assert worker is not None and not worker.done()
    aborted_after_wait = asyncio.Event()

    async def caller() -> None:
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            await stream.abort()
            assert worker.done()
            aborted_after_wait.set()
            raise

    task = asyncio.create_task(caller())
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert aborted_after_wait.is_set() and not WhisperStream.live
    whisper.release.set()


# --------------------------------------------------------------- session

@pytest.mark.asyncio
async def test_expiry_during_the_tail_transcription_leaves_no_worker(settings, clock: FakeClock, tmp_path):
    """Notes: the link drops while a segment transcribes; the tail task
    (untagged, so it survives the drop) is cut by the session's expiry. The
    expiry must cancel it and wait for its stream to close, not return
    with the worker still pending in its thread."""
    whisper = BlockingWhisper()
    stt = WhisperSTT(whisper, segmenter_factory=quick_segmenter)
    h = Harness(SessionRegistry(voice_services(settings, clock, tmp_path, stt), brain_name="test-brain",
                                keep_s=600), clock)
    try:
        await open_notes(h)
        _sid, stream = await start_recording(h)
        for n, pcm in enumerate(UTTERANCE):
            h.link.feed_audio(A.pack_audio(A.FMT_PCM16, stream, n, pcm))
        await settle(10)
        await asyncio.sleep(0.05)
        app = h.session.apps[-1]
        stt_stream = app.stt
        worker = stt_stream._worker
        assert worker is not None and not worker.done() and whisper.calls == 1
        session = h.session
        await h.disconnect()                                 # on_link_down: the tail goes to a thread
        await asyncio.sleep(0.05)
        assert whisper.calls == 2 and not worker.done()
        expiry = h.registry._expiry["dev-1"]
        clock.advance(600_000 + 1)                           # the session expires
        await expiry                                         # _expire -> session.shutdown(), to its return
        assert "dev-1" not in h.registry.sessions
        assert worker.done(), "the expiry returned with the STT worker still pending"
        assert not WhisperStream.live
        assert session.live_tasks == 0 and session.apps == []
        await spin()
        assert not WhisperStream.live
    finally:
        whisper.release.set()
        await h.finish()


@pytest.mark.asyncio
async def test_link_drop_during_the_tail_transcription_leaves_no_worker(settings, clock: FakeClock, tmp_path):
    """Chat: the turn task is cancelled by the drop; its cleanup aborts the
    stream and the detach waits for it, so a resume finds nothing running."""
    whisper = BlockingWhisper()
    stt = WhisperSTT(whisper, segmenter_factory=quick_segmenter)
    h = Harness(SessionRegistry(voice_services(settings, clock, tmp_path, stt), brain_name="test-brain",
                                keep_s=600), clock)
    try:
        sid = await open_chat(h)
        await h.send({"t": "ev.ptt", "sid": sid, "state": "start", "stream": 1})
        for n, pcm in enumerate(UTTERANCE):
            h.link.feed_audio(A.pack_audio(A.FMT_PCM16, 1, n, pcm))
        await settle(10)
        await h.send({"t": "ev.ptt", "sid": sid, "state": "stop", "stream": 1})
        await advance(h, L.LATE_FRAME_GRACE_MS)
        await asyncio.sleep(0.05)
        assert whisper.calls == 2                            # the segment and the tail, both blocked
        live = set(WhisperStream.live)
        assert len(live) == 1
        session = h.session
        assert h.task is not None
        h.link.disconnect()
        await h.task                                         # registry.handle: pump, detach, return
        assert not session.connected
        assert all(w.done() for w in live), "the detach returned with the STT worker still pending"
        assert not WhisperStream.live and session.live_tasks == 0
        await spin()
        assert not WhisperStream.live
    finally:
        whisper.release.set()
        await h.finish()

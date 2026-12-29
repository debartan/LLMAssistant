import asyncio

import numpy as np
import pytest

from pocket_brain.protocol import limits as L
from pocket_brain.services.stt import NullSTT, Segmenter, WhisperSTT, WhisperStream, rms_level

FRAME_SAMPLES = L.MIC_FRAME_SAMPLES


def loud_frame(amplitude: float = 0.3, hz: float = 440.0, n: int = 0) -> bytes:
    t = (np.arange(FRAME_SAMPLES) + n * FRAME_SAMPLES) / L.SAMPLE_RATE
    return (np.sin(2 * np.pi * hz * t) * amplitude * 32767).astype("<i2").tobytes()


SILENT = b"\x00\x00" * FRAME_SAMPLES


def test_rms_level_is_normalised():
    assert rms_level(SILENT) == 0.0
    assert 0.2 < rms_level(loud_frame(0.3)) < 0.25
    assert rms_level(b"") == 0.0


def test_segmenter_closes_after_a_pause_once_enough_speech():
    seg = Segmenter(silence_ms=500, min_speech_ms=1000, preroll_ms=100)
    closed = []
    for i in range(10):                       # 200 ms of leading silence: no segment
        closed += seg.feed(SILENT)
    assert closed == [] and seg.open_ms == 0
    for i in range(60):                       # 1.2 s of speech
        closed += seg.feed(loud_frame(n=i))
    assert closed == []
    for i in range(24):                       # 480 ms silence: still open
        closed += seg.feed(SILENT)
    assert closed == []
    closed += seg.feed(SILENT)                # 500 ms: closes
    assert len(closed) == 1 and seg.closed == 1
    # pre-roll (100 ms) + speech (1.2 s) + trailing silence (0.5 s)
    assert abs(len(closed[0]) / (L.SAMPLE_RATE * 2) - 1.8) < 0.05
    assert seg.open_ms == 0


def test_segmenter_drops_too_short_speech_and_pure_silence():
    seg = Segmenter(min_segment_ms=300, min_tail_ms=120)
    for i in range(4):                        # 80 ms of speech only: a click
        assert seg.feed(loud_frame(n=i)) == []
    assert seg.flush() == b""
    for i in range(12):                       # 240 ms: a one-word answer survives the tail flush
        assert seg.feed(loud_frame(n=i)) == []
    assert len(seg.flush()) == 12 * FRAME_SAMPLES * 2
    for _ in range(100):
        assert seg.feed(SILENT) == []
    assert seg.flush() == b""
    # the max_ms close keeps the 300 ms floor for a near-silent buffer
    seg = Segmenter(max_ms=1000, min_segment_ms=300, preroll_ms=0)
    closed = []
    for i in range(2):
        closed += seg.feed(loud_frame(n=i))
    for _ in range(48):
        closed += seg.feed(SILENT)
    assert closed == [] and seg.open_ms == 0


def test_segmenter_closes_a_short_utterance_after_a_long_pause():
    seg = Segmenter(silence_ms=500, min_speech_ms=1000, long_silence_ms=1500, preroll_ms=0)
    closed = []
    for i in range(25):                       # 500 ms of speech, under min_speech_ms
        closed += seg.feed(loud_frame(n=i))
    for _ in range(74):                       # 1480 ms of silence: still open
        closed += seg.feed(SILENT)
    assert closed == []
    closed += seg.feed(SILENT)                # 1500 ms: closes without waiting for max_ms
    assert len(closed) == 1 and seg.closed == 1 and seg.open_ms == 0
    assert abs(len(closed[0]) / (L.SAMPLE_RATE * 2) - 2.0) < 0.05


def test_segmenter_discards_too_short_speech_after_a_long_pause():
    seg = Segmenter(long_silence_ms=1500, min_segment_ms=300, preroll_ms=0)
    for i in range(10):                       # 200 ms of speech
        assert seg.feed(loud_frame(n=i)) == []
    for _ in range(75):                       # 1500 ms of silence
        assert seg.feed(SILENT) == []
    assert seg.closed == 0 and seg.open_ms == 0   # dropped, back to pre-roll


def test_segmenter_closes_at_max_length():
    seg = Segmenter(max_ms=2000, silence_ms=500, min_speech_ms=1000)
    closed = []
    for i in range(100):                      # 2 s of continuous speech
        closed += seg.feed(loud_frame(n=i))
    assert len(closed) == 1
    tail = []
    for i in range(20):                       # keeps going in a new segment (400 ms)
        tail += seg.feed(loud_frame(n=i))
    assert tail == [] and seg.open_ms > 0
    assert len(seg.flush()) > 0


@pytest.mark.asyncio
async def test_stream_transcribes_segments_while_feeding_and_only_the_tail_on_finish():
    calls: list[int] = []

    def fn(pcm: bytes) -> str:
        calls.append(len(pcm))
        return f"seg{len(calls)}"

    stream = WhisperStream(fn, Segmenter(silence_ms=200, min_speech_ms=400, preroll_ms=0))
    segs = stream.segments()
    for i in range(25):                       # 500 ms speech
        stream.feed(loud_frame(n=i))
    for _ in range(10):                       # 200 ms silence closes it
        stream.feed(SILENT)
    assert await asyncio.wait_for(anext(segs), 2.0) == "seg1"   # no fixed sleep: the thread pool sets the pace
    for i in range(30):                       # tail: 600 ms of speech, no pause
        stream.feed(loud_frame(n=i))
    text = await stream.finish()
    assert [s async for s in segs] == []      # the tail is not a live segment; the generator ends
    assert text == "seg1 seg2"
    assert len(calls) == 2                    # one segment plus the tail
    assert calls[1] == 30 * FRAME_SAMPLES * 2  # the tail only


@pytest.mark.asyncio
async def test_finish_without_speech_calls_nothing():
    calls = []
    stream = WhisperStream(lambda pcm: calls.append(1) or "x")
    for _ in range(50):
        stream.feed(SILENT)
    assert await stream.finish() == ""
    assert calls == []
    assert await stream.finish() == ""        # idempotent


@pytest.mark.asyncio
async def test_abort_stops_the_worker():
    stream = WhisperStream(lambda pcm: "never")
    stream.feed(loud_frame())
    await stream.abort()
    stream.feed(loud_frame())                 # ignored after abort
    assert stream.texts == []


@pytest.mark.asyncio
async def test_one_shot_transcribe_gates_silence():
    calls = []
    stt = WhisperSTT(lambda pcm: calls.append(1) or "spoken")
    assert await stt.transcribe(SILENT * 50) == ""
    assert calls == []
    speech = b"".join(loud_frame(n=i) for i in range(25))
    assert await stt.transcribe(speech) == "spoken"
    assert await NullSTT().transcribe(speech) == ""

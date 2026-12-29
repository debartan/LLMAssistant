"""Speaker.say / say_stream: sentence-wise synthesis ahead of pacing,
interruption, and the no-synthesiser path."""

import asyncio
from typing import AsyncIterator

import pytest

from pocket_brain.audio_out import Speaker
from pocket_brain.clock import FakeClock, settle
from pocket_brain.protocol import audio as A
from tests.conftest import FakeTTS


class Sink:
    def __init__(self) -> None:
        self.json: list[dict] = []
        self.audio: list[bytes] = []

    async def send_json(self, msg) -> None:  # type: ignore[no-untyped-def]
        self.json.append(msg.to_dict())

    async def send_audio(self, data: bytes) -> None:
        self.audio.append(data)

    def types(self) -> list[str]:
        return [m["t"] for m in self.json]

    def audio_ms(self) -> float:
        total = 0.0
        for data in self.audio:
            header, payload = A.unpack_audio(data)
            total += A.payload_duration_ms(header.fmt, payload)
        return total


class GatedTTS(FakeTTS):
    """The sentence "Second one." waits for ``gate``."""

    def __init__(self) -> None:
        super().__init__(ms_per_sentence=200)
        self.gate = asyncio.Event()

    async def synthesize(self, text: str) -> AsyncIterator[bytes]:
        if text == "Second one.":
            await self.gate.wait()
        async for chunk in super().synthesize(text):
            yield chunk


def make(clock: FakeClock, tts):  # type: ignore[no-untyped-def]
    sink = Sink()
    ids = iter(range(128, 256))
    speaker = Speaker(sink.send_json, sink.send_audio, clock, next_stream=lambda: next(ids), tts=tts,
                      chunk_ms=40, preroll_ms=200, ahead_ms=1500, play_buf_ms=4000)
    return speaker, sink


async def run(clock: FakeClock, task: asyncio.Task, *, step_ms: int = 20, max_ms: int = 20_000, until=None) -> None:  # type: ignore[no-untyped-def]
    elapsed = 0
    await settle(6)
    while not task.done() and elapsed < max_ms and not (until is not None and until()):
        clock.advance(step_ms)
        elapsed += step_ms
        await settle(6)


async def sentences(*items: str) -> AsyncIterator[str]:
    for item in items:
        yield item


@pytest.mark.asyncio
async def test_say_stream_speaks_sentences_in_order(clock: FakeClock):
    tts = FakeTTS(ms_per_sentence=200)
    speaker, sink = make(clock, tts)
    task = asyncio.create_task(speaker.say_stream(sentences("One.", "Two.", "Three.")))
    await run(clock, task)
    assert task.result() is not None
    assert tts.calls == ["One.", "Two.", "Three."] == speaker.spoken
    assert sink.types()[0] == "audio.play" and sink.json[0]["stream"] == 128
    assert sink.types()[-1] == "audio.end" and sink.json[-1]["stream"] == 128
    assert sink.audio_ms() == pytest.approx(600, abs=1)
    assert speaker.playing                       # until the device reports done
    speaker.on_report(128, "done", 600, 0)
    assert not speaker.playing


@pytest.mark.asyncio
async def test_first_sentence_plays_while_the_next_is_still_synthesising(clock: FakeClock):
    tts = GatedTTS()
    speaker, sink = make(clock, tts)
    task = asyncio.create_task(speaker.say_stream(sentences("First one.", "Second one.")))
    await run(clock, task, until=lambda: sink.audio_ms() >= 200)
    assert "audio.play" in sink.types() and "audio.end" not in sink.types()
    assert sink.audio_ms() == pytest.approx(200, abs=1)
    tts.gate.set()
    await run(clock, task)
    assert task.done() and sink.types()[-1] == "audio.end"
    assert sink.audio_ms() == pytest.approx(400, abs=1)


@pytest.mark.asyncio
async def test_stop_cancels_synthesis_and_sends_one_audio_stop(clock: FakeClock):
    tts = GatedTTS()
    speaker, sink = make(clock, tts)
    task = asyncio.create_task(speaker.say_stream(sentences("First one.", "Second one.", "Third one.")))
    await run(clock, task, until=lambda: sink.audio_ms() >= 200)
    await speaker.stop()
    await settle(6)
    assert task.done() and task.result() is not None
    assert sink.types().count("audio.stop") == 1 and "audio.end" not in sink.types()
    assert not speaker.playing
    assert tts.calls == ["First one."]           # the gated sentence never rendered
    assert speaker.spoken == ["First one.", "Second one."]
    await speaker.stop()                          # idempotent
    assert sink.types().count("audio.stop") == 1


@pytest.mark.asyncio
async def test_say_without_synthesiser_or_text_returns_none(clock: FakeClock):
    speaker, sink = make(clock, None)
    assert await speaker.say("Hello.") is None
    assert sink.json == [] and not speaker.playing
    speaker2, sink2 = make(clock, FakeTTS())
    assert await speaker2.say("   ") is None
    assert sink2.json == [] and not speaker2.playing


@pytest.mark.asyncio
async def test_cancelling_say_stream_stops_the_stream(clock: FakeClock):
    tts = GatedTTS()
    speaker, sink = make(clock, tts)
    task = asyncio.create_task(speaker.say_stream(sentences("First one.", "Second one.")))
    await run(clock, task, until=lambda: sink.audio_ms() >= 200)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert sink.types().count("audio.stop") == 1
    assert not speaker.playing


@pytest.mark.asyncio
async def test_new_say_interrupts_the_previous_one(clock: FakeClock):
    tts = GatedTTS()
    speaker, sink = make(clock, tts)
    first = asyncio.create_task(speaker.say_stream(sentences("First one.", "Second one.")))
    await run(clock, first, until=lambda: sink.audio_ms() >= 200)
    second = asyncio.create_task(speaker.say("Again."))
    await run(clock, second)
    types = sink.types()
    assert types.count("audio.stop") == 1 and types.count("audio.play") == 2
    assert sink.json[-1] == {"t": "audio.end", "stream": 129}
    assert first.done() and second.result() is not None
    assert speaker.spoken == ["First one.", "Second one.", "Again."]


@pytest.mark.asyncio
async def test_long_sentence_still_ends_when_synthesis_outruns_pacing(clock: FakeClock):
    # 20 chunks of 100 ms arrive at once; the pacer lets ~1.7 s out and
    # holds the rest, so synthesis finishes while the queue is full.
    tts = FakeTTS(ms_per_sentence=2000, chunks=20)
    speaker, sink = make(clock, tts)
    task = asyncio.create_task(speaker.say("A very long sentence."))
    await run(clock, task, max_ms=10_000)
    assert task.done() and task.result() is not None
    assert sink.types()[-1] == "audio.end"
    assert sink.audio_ms() == pytest.approx(2000, abs=1)


class FailingTTS(FakeTTS):
    async def synthesize(self, text: str) -> AsyncIterator[bytes]:
        async for chunk in super().synthesize(text):
            yield chunk
        raise RuntimeError("voice died")


@pytest.mark.asyncio
async def test_synthesis_error_still_ends_the_audio_sent_so_far(clock: FakeClock):
    speaker, sink = make(clock, FailingTTS())
    task = asyncio.create_task(speaker.say("Short."))
    await run(clock, task)
    assert task.result() is not None
    assert sink.types() == ["audio.play", "audio.end"]


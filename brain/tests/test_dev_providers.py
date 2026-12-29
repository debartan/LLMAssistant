"""The offline development providers used by the simulator and the soak."""

import asyncio

import pytest

from pocket_brain.config import Settings
from pocket_brain.protocol import limits as L
from pocket_brain.services import build_stt, build_tts
from pocket_brain.services.stt import ScriptedSTT
from pocket_brain.services.tts import SilenceTTS

FRAME = b"\x00\x00" * L.MIC_FRAME_SAMPLES


async def _collect(it):
    return [s async for s in it]


@pytest.mark.asyncio
async def test_scripted_stt_needs_a_few_frames():
    stt = ScriptedSTT("hello there", min_frames=5)
    short = stt.open()
    for _ in range(3):
        short.feed(FRAME)
    assert await short.finish() == ""
    long = stt.open()
    for _ in range(5):
        long.feed(FRAME)
    drain = asyncio.create_task(_collect(long.segments()))   # segments() blocks until finish()/abort()
    await asyncio.sleep(0)
    assert await long.finish() == "hello there"
    assert await asyncio.wait_for(drain, 1.0) == []          # no live segments
    assert long.texts == ["hello there"]                     # the SttStream contract Notes relies on
    assert await stt.transcribe(FRAME * 5) == "hello there"
    assert await stt.transcribe(FRAME * 2) == ""


@pytest.mark.asyncio
async def test_scripted_stream_segments_end_on_finish_and_abort():
    stt = ScriptedSTT("x")
    stream = stt.open()
    task = asyncio.create_task(_collect(stream.segments()))
    await asyncio.sleep(0)
    await stream.finish()
    assert await asyncio.wait_for(task, 1.0) == []
    aborted = stt.open()
    task = asyncio.create_task(_collect(aborted.segments()))
    await asyncio.sleep(0)
    await aborted.abort()
    assert await asyncio.wait_for(task, 1.0) == []


@pytest.mark.asyncio
async def test_silence_tts_length_follows_the_words():
    tts = SilenceTTS(ms_per_word=100)
    pcm = b"".join([chunk async for chunk in tts.synthesize("one two three")])
    assert len(pcm) == 16000 * 2 * 300 // 1000
    assert set(pcm) == {0}
    assert all(len(c) <= 16000 * 2 * 40 // 1000 for c in [c async for c in tts.synthesize("one two three")])


@pytest.mark.asyncio
async def test_services_close_stops_every_provider_that_can_be_stopped():
    from pocket_brain.clock import FakeClock
    from pocket_brain.services import Services
    from pocket_brain.services.llm import EchoLLM

    class StoppableTTS(SilenceTTS):
        closed = 0

        async def close(self) -> None:
            self.closed += 1

    class SyncCloseSTT(ScriptedSTT):
        closed = 0

        def close(self) -> None:
            self.closed += 1

    tts, stt = StoppableTTS(), SyncCloseSTT()
    services = Services(Settings(), stt, tts, EchoLLM(), FakeClock())   # EchoLLM has no close: skipped
    await services.close()
    await services.close()
    assert tts.closed == 2 and stt.closed == 2


def test_providers_are_selectable_by_settings():
    s = Settings()
    s.stt_provider, s.scripted_text = "scripted", "what time is it"
    s.tts_provider = "silence"
    stt = build_stt(s)
    assert stt.name == "scripted" and stt.text == "what time is it"
    assert build_tts(s).name == "silence"

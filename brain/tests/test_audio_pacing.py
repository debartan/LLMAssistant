import asyncio

import pytest

from pocket_brain.audio_out import PlaybackStream, Speaker
from pocket_brain.clock import FakeClock, settle
from pocket_brain.protocol import audio as A
from pocket_brain.protocol import limits as L


class Sink:
    def __init__(self):
        self.json = []
        self.audio = []

    async def send_json(self, msg):
        self.json.append(msg.to_dict())

    async def send_audio(self, data):
        self.audio.append(data)

    def audio_ms(self):
        total = 0.0
        for data in self.audio:
            header, payload = A.unpack_audio(data)
            total += A.payload_duration_ms(header.fmt, payload)
        return total


def pcm_ms(ms: int) -> bytes:
    return b"\x00\x00" * (L.SAMPLE_RATE * ms // 1000)


async def drive(clock: FakeClock, task: asyncio.Task, stream: PlaybackStream, sink: Sink, *, step_ms=10,
                report=True, until_ms=20_000):
    """Advance virtual time until the sender task finishes; report the
    device's play position like a device would."""
    max_lead = 0.0
    start = clock.monotonic()
    while not task.done() and (clock.monotonic() - start) * 1000 < until_ms:
        clock.advance(step_ms)
        await settle(3)
        lead = sink.audio_ms() - stream.pos_ms()
        max_lead = max(max_lead, lead)
        if report and stream.started and int((clock.monotonic() - start) * 1000) % 250 == 0:
            stream.on_report("playing", int(stream.pos_ms()), int(lead))
    return max_lead


@pytest.mark.asyncio
async def test_pacing_never_runs_too_far_ahead(clock: FakeClock):
    sink = Sink()
    stream = PlaybackStream(sink.send_json, sink.send_audio, clock, stream=128, chunk_ms=40,
                            preroll_ms=200, ahead_ms=1500, play_buf_ms=4000)
    pcm = pcm_ms(5000)

    async def send_all():
        await stream.send(pcm)
        await stream.end()

    task = asyncio.create_task(send_all())
    await settle(3)
    assert sink.json[0]["t"] == "audio.play" and sink.json[0]["stream"] == 128
    first_burst = sink.audio_ms()
    assert 1500 <= first_burst <= 1500 + 40            # ahead_ms plus one chunk
    max_lead = await drive(clock, task, stream, sink)
    assert task.done()
    assert sink.json[-1]["t"] == "audio.end"
    assert sink.audio_ms() == 5000
    assert max_lead <= 1500 + 200 + 40 + 1


@pytest.mark.asyncio
async def test_report_resyncs_position_and_underrun_grows_lead(clock: FakeClock):
    sink = Sink()
    stream = PlaybackStream(sink.send_json, sink.send_audio, clock, stream=129, chunk_ms=40,
                            preroll_ms=200, ahead_ms=1000, play_buf_ms=4000)
    task = asyncio.create_task(stream.send(pcm_ms(3000)))
    await settle(3)
    assert sink.audio_ms() == pytest.approx(1040, abs=40)   # ahead_ms plus one chunk
    # the device reports it is behind our model: sending pauses
    stream.on_report("playing", 0, 1040)
    clock.advance(500)
    await settle(3)
    assert sink.audio_ms() <= 1040 + 500 + 40
    stream.on_report("underrun", 1700, 0)
    assert stream.ahead_ms == 1500
    await drive(clock, task, stream, sink, report=False)
    assert sink.audio_ms() == 3000


def test_underrun_growth_stops_a_margin_below_the_device_buffer(clock: FakeClock):
    sink = Sink()
    stream = PlaybackStream(sink.send_json, sink.send_audio, clock, stream=133, chunk_ms=40,
                            preroll_ms=200, ahead_ms=L.ahead_ms_for(4000), play_buf_ms=4000)
    assert stream.ahead_ms == L.MAX_AHEAD_MS
    for _ in range(4):
        stream.on_report("underrun", 0, 0)
    assert stream.ahead_ms == 4000 - L.AHEAD_MARGIN_MS           # preroll, a chunk and jitter still fit
    # A send-ahead asked above the margin is clamped at construction.
    clamped = PlaybackStream(sink.send_json, sink.send_audio, clock, stream=134, chunk_ms=40,
                             preroll_ms=200, ahead_ms=5000, play_buf_ms=2000)
    assert clamped.ahead_ms == 2000 - L.AHEAD_MARGIN_MS


@pytest.mark.asyncio
async def test_stop_flushes_and_resets(clock: FakeClock):
    sink = Sink()
    stream = PlaybackStream(sink.send_json, sink.send_audio, clock, stream=130, chunk_ms=40,
                            preroll_ms=200, ahead_ms=400, play_buf_ms=2000)
    task = asyncio.create_task(stream.send(pcm_ms(4000)))
    await settle(3)
    sent_before = len(sink.audio)
    await stream.stop()
    await settle(3)
    assert sink.json[-1]["t"] == "audio.stop" and sink.json[-1]["stream"] == 130
    clock.advance(2000)
    await settle(3)
    assert task.done() and len(sink.audio) == sent_before
    assert stream.done.is_set()


@pytest.mark.asyncio
async def test_wait_done_uses_device_report_or_grace(clock: FakeClock):
    sink = Sink()
    stream = PlaybackStream(sink.send_json, sink.send_audio, clock, stream=131, chunk_ms=40,
                            preroll_ms=0, ahead_ms=1000, play_buf_ms=2000)
    await stream.send(pcm_ms(400))
    await stream.end()
    waiter = asyncio.create_task(stream.wait_done())
    await settle(3)
    assert not waiter.done()
    stream.on_report("done", 400, 0)
    await settle(8)
    assert waiter.done()

    stream2 = PlaybackStream(sink.send_json, sink.send_audio, clock, stream=132, chunk_ms=40,
                             preroll_ms=0, ahead_ms=1000, play_buf_ms=2000)
    await stream2.send(pcm_ms(400))
    await stream2.end()
    waiter = asyncio.create_task(stream2.wait_done())
    for _ in range(25):
        clock.advance(100)
        await settle(6)
    assert waiter.done()                           # drained in the model plus 500 ms grace


@pytest.mark.asyncio
async def test_speaker_interrupts_previous_stream_and_encodes_adpcm(clock: FakeClock):
    sink = Sink()
    streams = iter(range(140, 200))
    speaker = Speaker(sink.send_json, sink.send_audio, clock, next_stream=lambda: next(streams), fmt="adpcm",
                      chunk_ms=20, preroll_ms=100, ahead_ms=300, play_buf_ms=2000)
    first = asyncio.create_task(speaker.play_pcm(pcm_ms(2000)))
    await settle(3)
    assert speaker.playing
    second = asyncio.create_task(speaker.play_pcm(pcm_ms(200)))
    await settle(4)
    stops = [m for m in sink.json if m["t"] == "audio.stop"]
    assert stops and stops[0]["stream"] == 140
    header, payload = A.unpack_audio(sink.audio[-1])
    assert header.fmt == A.FMT_ADPCM and header.stream == 141
    assert len(payload) == A.ADPCM_HEADER_BYTES + 160
    for _ in range(50):
        clock.advance(20)
        await settle(3)
    assert first.done() and second.done()

import asyncio

import numpy as np
import pytest

from pocket_brain.services.tts import NullTTS, PiperTTS, Resampler, read_voice_sample_rate

SRC_RATE = 22050


def sine(seconds: float, rate: int, hz: float = 440.0) -> bytes:
    t = np.arange(int(rate * seconds)) / rate
    return (np.sin(2 * np.pi * hz * t) * 0.3 * 32767).astype("<i2").tobytes()


class FakeStdin:
    def __init__(self) -> None:
        self.data = b""
        self.closed = False

    def write(self, data: bytes) -> None:
        self.data += data

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True


class FakeStdout:
    def __init__(self, chunks: list[bytes], delay: float = 0.0) -> None:
        self.chunks = list(chunks)
        self.delay = delay

    async def read(self, n: int) -> bytes:
        if self.delay:
            await asyncio.sleep(self.delay)
        if not self.chunks:
            return b""
        return self.chunks.pop(0)


class FakeProcess:
    def __init__(self, chunks: list[bytes], delay: float = 0.0) -> None:
        self.stdin = FakeStdin()
        self.stdout = FakeStdout(chunks, delay)
        self.killed = False
        self.waited = False

    def kill(self) -> None:
        self.killed = True

    async def wait(self) -> int:
        self.waited = True
        return 0


def test_resampler_keeps_length_ratio_and_phase_across_chunks():
    pcm = sine(1.0, SRC_RATE)
    r = Resampler(SRC_RATE, 16000)
    out = b"".join(r.process(pcm[i:i + 4410]) for i in range(0, len(pcm), 4410)) + r.flush()
    assert abs(len(out) // 2 - 16000) <= 2
    # no seam discontinuities: the largest sample-to-sample jump of a 440 Hz
    # sine at 16 kHz is well below the amplitude
    samples = np.frombuffer(out, dtype="<i2").astype(np.int32)
    assert np.max(np.abs(np.diff(samples))) < 0.3 * 32767 * 0.2
    assert Resampler(16000, 16000).process(pcm) == pcm


@pytest.mark.asyncio
async def test_piper_streams_resampled_chunks_and_respawns(tmp_path):
    procs: list[FakeProcess] = []

    async def spawn() -> FakeProcess:
        proc = FakeProcess([sine(0.1, SRC_RATE), sine(0.1, SRC_RATE)])
        procs.append(proc)
        return proc

    voice = tmp_path / "voice.onnx"
    voice.write_bytes(b"")
    (tmp_path / "voice.onnx.json").write_text('{"audio": {"sample_rate": 22050}}')
    assert read_voice_sample_rate(voice) == 22050
    tts = PiperTTS("piper", str(voice), spawn=spawn)
    out = b"".join([chunk async for chunk in tts.synthesize("Hello,   world")])
    assert abs(len(out) // 2 - 3200) <= 2                 # 200 ms at 16 kHz
    assert procs[0].stdin.data == b"Hello, world\n" and procs[0].stdin.closed
    assert procs[0].killed and procs[0].waited
    await asyncio.sleep(0)                                # the pre-spawn task runs
    assert len(procs) == 2                                # the next process is ready
    out2 = b"".join([chunk async for chunk in tts.synthesize("Again")])
    assert len(out2) == len(out)
    assert tts.synthesised == 2
    await tts.close()


@pytest.mark.asyncio
async def test_cancelled_synthesis_kills_the_process():
    procs: list[FakeProcess] = []

    async def spawn() -> FakeProcess:
        proc = FakeProcess([sine(0.1, SRC_RATE)] * 50, delay=0.01)
        procs.append(proc)
        return proc

    tts = PiperTTS("piper", "voice.onnx", spawn=spawn, source_rate=SRC_RATE, prespawn=False)
    gen = tts.synthesize("A long sentence")
    first = await gen.__anext__()
    assert first
    await gen.aclose()
    assert procs[0].killed


@pytest.mark.asyncio
async def test_null_tts_yields_nothing():
    assert [c async for c in NullTTS().synthesize("hi")] == []

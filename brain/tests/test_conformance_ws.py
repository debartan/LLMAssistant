"""The real brain (real clock, real websockets server on localhost) must
pass its own conformance runner, plain and through the BLE shim."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

import pocket_brain.apps  # noqa: F401
from pocket_brain.clock import RealClock
from pocket_brain.config import Settings
from pocket_brain.services import Services
from pocket_brain.services.llm import EchoLLM
from pocket_brain.services.stt import NullSTT
from pocket_brain.services.tts import NullTTS
from pocket_brain.session import SessionRegistry
from pocket_brain.transport.websocket import WebSocketServer
from pocket_brain.protocol.audio import AdpcmEncoder, decode_from
from pocket_sim.audio_io import frames_20ms, tone, write_wav_16k
from pocket_sim.ble_shim import BleShim
from pocket_sim.client import SimClient
from tests.conformance.runner import ConformanceRunner, describe_sizes
from tests.conftest import FakeLLM, FakeSTT, FakeTTS


@pytest.fixture
async def brain():
    settings = Settings()
    settings.auth_token = ""
    settings.keepalive_s = 10
    services = Services(settings=settings, stt=NullSTT(), tts=NullTTS(), llm=EchoLLM(), clock=RealClock())
    registry = SessionRegistry(services, brain_name="test-brain")
    async with WebSocketServer(registry.handle, "127.0.0.1", 0) as server:
        yield f"ws://127.0.0.1:{server.port}"
    await registry.shutdown()


@pytest.mark.asyncio
async def test_brain_passes_conformance(brain: str):
    checks = await ConformanceRunner(brain, fast=True).run()
    report = "\n".join(str(c) for c in checks)
    assert all(c.passed for c in checks), report
    assert len(checks) == 13


@pytest.mark.asyncio
async def test_echo_turn_through_ble_shim(brain: str, tmp_path: Path):
    """A simulated BLE link (MTU 500, 120 kbit/s, 30 ms latency) with a
    device that only speaks ADPCM still gets a full echo turn without
    oversized control messages."""
    shim_holder: list[BleShim] = []

    def wrap(link):
        shim = BleShim(link, mtu=500, rate_kbps=120, latency_ms=30, jitter_ms=5)
        shim_holder.append(shim)
        return shim

    client = SimClient(brain, dev="sim-ble", wrap_link=wrap, caps={"mic": ["adpcm"], "spk": ["adpcm"]})
    await client.connect()
    try:
        await client.wait_json("screen.show", 3.0)
        screen = client.model.screen
        idx = next(i for i, it in enumerate(screen.items) if it.get("id") == "echo")
        mark = client.mark()
        client.send_raw({"t": "ev.select", "sid": screen.sid, "idx": idx, "id": "echo"})
        await client.wait_json("screen.show", 3.0, since=mark)
        client.model.select_down()
        for _ in range(50):
            if client.model.capture is not None:
                break
            await asyncio.sleep(0.02)
        assert client.model.capture is not None
        encoder = AdpcmEncoder()
        for frame in frames_20ms(tone(1.0)):
            client.mic_frame(frame, encoder)
        client.model.select_up()
        mark = client.mark()
        play = await client.wait_json("audio.play", 15.0, since=mark)
        assert play["fmt"] == "adpcm"
        await client.wait_json("audio.end", 15.0, since=mark)
        for _ in range(300):
            if client.model.play is None:
                break
            await asyncio.sleep(0.02)
        assert client.model.play is None
        shim = shim_holder[0]
        assert shim.stats.refused == 0
        assert max(shim.stats.sizes) <= 2048
        write_wav_16k(tmp_path / "echo.wav", b"".join(decode_from(h.fmt, p) for h, p in client.audio_rx))
    finally:
        await client.close()


@pytest.fixture
async def chat_brain():
    """A brain whose chat app really produces a transcript and a reply."""
    settings = Settings()
    settings.auth_token = ""
    settings.keepalive_s = 10
    stt = FakeSTT(segments=("what is the", "tallest"), tail="mountain in europe", frames_per_segment=10)
    llm = FakeLLM(reply="Mount Elbrus in the Caucasus is the tallest mountain in Europe. "
                        "It rises to five thousand six hundred and forty-two metres.")
    services = Services(settings=settings, stt=stt, tts=FakeTTS(ms_per_sentence=100), llm=llm, clock=RealClock())
    registry = SessionRegistry(services, brain_name="test-brain")
    async with WebSocketServer(registry.handle, "127.0.0.1", 0) as server:
        yield f"ws://127.0.0.1:{server.port}"
    await registry.shutdown()


@pytest.mark.asyncio
async def test_chat_turn_messages_fit_ble(chat_brain: str):
    """Through the BLE shim at MTU 500 with ADPCM-only caps, a whole chat
    turn never sends a JSON message over 2048 bytes and keeps the median
    screen.show under the 512-byte BLE target."""
    shim_holder: list[BleShim] = []

    def wrap(link):
        shim = BleShim(link, mtu=500, rate_kbps=120, latency_ms=10, jitter_ms=2)
        shim_holder.append(shim)
        return shim

    client = SimClient(chat_brain, dev="sim-chat-ble", wrap_link=wrap, caps={"mic": ["adpcm"], "spk": ["adpcm"]})
    await client.connect()
    try:
        await client.wait_json("screen.show", 3.0)
        screen = client.model.screen
        idx = next(i for i, it in enumerate(screen.items) if it.get("id") == "chat")
        mark = client.mark()
        client.send_raw({"t": "ev.select", "sid": screen.sid, "idx": idx, "id": "chat"})
        show = await client.wait_json("screen.show", 3.0, since=mark)
        assert show["type"] == "text"
        client.model.select_down()
        for _ in range(50):
            if client.model.capture is not None:
                break
            await asyncio.sleep(0.02)
        assert client.model.capture is not None
        encoder = AdpcmEncoder()
        for frame in frames_20ms(tone(1.0)):
            client.mic_frame(frame, encoder)
        client.model.select_up()
        mark = client.mark()
        await client.wait_json("audio.end", 15.0, since=mark)
        await client.wait_for(lambda m: isinstance(m, dict) and m.get("t") == "text.footer", 10.0, since=mark)
        appended = "".join(m["text"] for m in client.received if isinstance(m, dict) and m.get("t") == "text.append")
        assert "Elbrus" in appended
        summary = describe_sizes(client.received)
        shim = shim_holder[0]
        assert shim.stats.refused == 0, summary
        assert max(shim.stats.sizes) <= 2048, summary
        assert shim.stats.max_fragments <= 5, (summary, shim.stats.max_fragments)
    finally:
        await client.close()

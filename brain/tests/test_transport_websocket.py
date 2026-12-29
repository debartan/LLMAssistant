import asyncio

import pytest

from pocket_brain.protocol import audio as A
from pocket_brain.transport.base import Incoming, LinkClosed
from pocket_brain.transport.websocket import WebSocketLink, WebSocketServer, connect


@pytest.mark.asyncio
async def test_json_and_audio_round_trip_over_localhost():
    received: list[Incoming] = []
    done = asyncio.Event()

    async def handler(link: WebSocketLink) -> None:
        await link.send_json({"t": "welcome", "proto": 1, "brain": "t", "session": "s"})
        async for incoming in link:
            received.append(incoming)
            if incoming.kind == "audio":
                await link.send_audio(incoming.audio)
                break
        done.set()

    async with WebSocketServer(handler, "127.0.0.1", 0) as server:
        client = await connect(f"ws://127.0.0.1:{server.port}")
        first = await client.__anext__()
        assert first.json == {"t": "welcome", "proto": 1, "brain": "t", "session": "s"}
        await client.send_json({"t": "hello", "proto": 1, "dev": "d", "fw": "0"})
        frame = A.pack_audio(A.FMT_PCM16, 1, 0, b"\x01\x00" * 320)
        await client.send_audio(frame)
        echo = await client.__anext__()
        assert echo.audio == frame
        await asyncio.wait_for(done.wait(), 5)
        await client.close()

    assert received[0].json["t"] == "hello"
    assert received[1].audio == frame


@pytest.mark.asyncio
async def test_bad_json_text_is_reported_not_raised():
    got: list[Incoming] = []
    seen = asyncio.Event()

    async def handler(link: WebSocketLink) -> None:
        async for incoming in link:
            got.append(incoming)
            break
        seen.set()

    async with WebSocketServer(handler, "127.0.0.1", 0) as server:
        client = await connect(f"ws://127.0.0.1:{server.port}")
        await client._ws.send("{not json")
        await asyncio.wait_for(seen.wait(), 5)           # no fixed sleep: wait for the frame to land
        await client.close()
    assert got and got[0].error == "bad_json" and got[0].raw == "{not json"


@pytest.mark.asyncio
async def test_send_after_peer_closed_raises_link_closed():
    async def handler(link: WebSocketLink) -> None:
        await link.close()

    async with WebSocketServer(handler, "127.0.0.1", 0) as server:
        client = await connect(f"ws://127.0.0.1:{server.port}")
        with pytest.raises(StopAsyncIteration):
            await client.__anext__()
        with pytest.raises(LinkClosed):
            await client.send_json({"t": "ping"})

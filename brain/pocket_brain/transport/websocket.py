"""WebSocket transport on ``websockets`` 17: one JSON message per text frame,
one audio message per binary frame. No reliance on WebSocket-level ping
(the protocol has its own keepalive)."""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any, AsyncIterator, Awaitable, Callable

from websockets.asyncio.client import connect as ws_connect
from websockets.asyncio.server import serve as ws_serve
from websockets.exceptions import ConnectionClosed

from .base import MAX_RX_BYTES, Incoming, LinkClosed, dump_json, parse_text

CLOSE_TIMEOUT_S = 1.0      # bound on the WebSocket close handshake (the protocol does not need it)


class WebSocketLink:
    """A ``Link`` over one WebSocket connection (server or client side)."""

    def __init__(self, ws: Any) -> None:
        self._ws = ws
        self._send_lock = asyncio.Lock()
        self._closed = False

    @property
    def peer(self) -> str:
        addr = getattr(self._ws, "remote_address", None)
        if isinstance(addr, tuple) and len(addr) >= 2:
            return f"{addr[0]}:{addr[1]}"
        return str(addr or "?")

    async def send_json(self, msg: dict[str, Any]) -> None:
        await self._send(dump_json(msg))

    async def send_audio(self, data: bytes) -> None:
        await self._send(bytes(data))

    async def _send(self, payload: str | bytes) -> None:
        if self._closed:
            raise LinkClosed()
        try:
            async with self._send_lock:
                await self._ws.send(payload)
        except ConnectionClosed as exc:
            self._closed = True
            raise LinkClosed() from exc

    def __aiter__(self) -> AsyncIterator[Incoming]:
        return self

    async def __anext__(self) -> Incoming:
        try:
            frame = await self._ws.recv()
        except ConnectionClosed:
            self._closed = True
            raise StopAsyncIteration
        if isinstance(frame, (bytes, bytearray, memoryview)):
            return Incoming(audio=bytes(frame))
        return parse_text(str(frame))

    async def close(self) -> None:
        self._closed = True
        with contextlib.suppress(Exception):
            await self._ws.close()


Handler = Callable[[WebSocketLink], Awaitable[None]]


class WebSocketServer:
    """``async with WebSocketServer(handler, host, port) as server: ...``

    ``handler`` receives one ``WebSocketLink`` per connection and returns
    when the session is over. ``server.port`` is the bound port (useful with
    port 0 in tests)."""

    def __init__(self, handler: Handler, host: str = "0.0.0.0", port: int = 8765) -> None:
        self._handler = handler
        self._host = host
        self._port = port
        self._server: Any = None

    async def __aenter__(self) -> "WebSocketServer":
        async def on_connection(ws: Any) -> None:
            await self._handler(WebSocketLink(ws))

        self._server = await ws_serve(
            on_connection, self._host, self._port,
            max_size=MAX_RX_BYTES, ping_interval=None, ping_timeout=None,
            # Devices, the simulator and the tools send no Origin header;
            # browsers always do. Refusing it keeps a web page the operator
            # opens from driving the brain (cross-site WebSocket hijacking).
            origins=[None],
            # The protocol does not rely on the WebSocket close handshake
            # (PROTOCOL.md section 1): a half-open peer must not hold a
            # close() for the default 10 s.
            close_timeout=CLOSE_TIMEOUT_S,
        )
        return self

    async def __aexit__(self, *exc: Any) -> None:
        self._server.close()
        with contextlib.suppress(Exception):
            await self._server.wait_closed()

    @property
    def port(self) -> int:
        for sock in self._server.sockets:
            return int(sock.getsockname()[1])
        return self._port


async def connect(uri: str) -> WebSocketLink:
    """Client side: used by the simulator and by tools that act as a device."""
    ws = await ws_connect(uri, max_size=MAX_RX_BYTES, ping_interval=None, ping_timeout=None,
                          close_timeout=CLOSE_TIMEOUT_S)
    return WebSocketLink(ws)

"""The simulator's connection loop: a ``DeviceModel`` on a real link.

``SimClient`` pumps incoming messages into the model, ticks it every 20 ms,
sends what it emits, and keeps a log of everything received so tools and
tests can wait for a particular message.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import Any, Awaitable, Callable

from pocket_brain.clock import RealClock
from pocket_brain.protocol import audio as A
from pocket_brain.transport.base import Incoming, Link, LinkClosed, dump_json
from pocket_brain.transport.websocket import connect

from .device_model import DeviceModel

log = logging.getLogger("pocket_sim")

JsonDict = dict[str, Any]
TICK_S = 0.02


class SimClient:
    def __init__(self, uri: str, *, dev: str = "sim-0001", caps: JsonDict | None = None,
                 settings: JsonDict | None = None, session: str | None = None, auth: str | None = None,
                 wrap_link: Callable[[Link], Link] | None = None,
                 on_incoming: Callable[[Any], None] | None = None) -> None:
        self.uri = uri
        self.clock = RealClock()
        self.model = DeviceModel(self._outgoing, self.clock, dev=dev, caps=caps, settings=settings, auth=auth)
        self.model.session = session
        self.wrap_link = wrap_link
        self.on_incoming = on_incoming
        self.link: Link | None = None
        self.received: list[Any] = []          # dicts and audio bytes, in arrival order
        self.received_at: list[float] = []
        self._changed = asyncio.Event()
        self._outbox: asyncio.Queue[Any] = asyncio.Queue()
        self._tasks: list[asyncio.Task[Any]] = []
        self.closed = asyncio.Event()
        self.audio_rx: list[tuple[A.AudioHeader, bytes]] = []
        self.on_audio_payload: Callable[[A.AudioHeader, bytes], None] | None = None

    # -- lifecycle

    async def connect(self) -> None:
        link = await connect(self.uri)
        self.link = self.wrap_link(link) if self.wrap_link else link
        self.closed.clear()
        self._tasks = [asyncio.create_task(self._reader()), asyncio.create_task(self._sender()),
                       asyncio.create_task(self._ticker())]
        self.model.start()

    async def close(self) -> None:
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with contextlib.suppress(BaseException):
                await task
        self._tasks = []
        if self.link is not None:
            with contextlib.suppress(Exception):
                await self.link.close()
        self.link = None
        self.model.disconnect()
        self.closed.set()

    async def run(self) -> None:
        """Return when the link closes."""
        await self.closed.wait()

    # -- plumbing

    def _outgoing(self, msg: Any) -> None:
        self._outbox.put_nowait(msg)

    async def _sender(self) -> None:
        assert self.link is not None
        try:
            while True:
                msg = await self._outbox.get()
                if isinstance(msg, (bytes, bytearray)):
                    await self.link.send_audio(bytes(msg))
                else:
                    await self.link.send_json(msg)
        except (LinkClosed, asyncio.CancelledError):
            return

    async def _reader(self) -> None:
        assert self.link is not None
        try:
            async for incoming in self.link:
                self._on_incoming(incoming)
        except (LinkClosed, asyncio.CancelledError):
            pass
        finally:
            self.model.disconnect()
            self.closed.set()

    def _on_incoming(self, incoming: Incoming) -> None:
        now = time.monotonic()
        if incoming.audio is not None:
            self.received.append(incoming.audio)
            self.received_at.append(now)
            self.model.handle_audio(incoming.audio)
            with contextlib.suppress(Exception):
                header, payload = A.unpack_audio(incoming.audio)
                self.audio_rx.append((header, payload))
                if self.on_audio_payload is not None:
                    self.on_audio_payload(header, payload)
        elif incoming.json is not None:
            self.received.append(incoming.json)
            self.received_at.append(now)
            # Through handle_text so the device's size limit applies, as the
            # firmware checks the raw frame before parsing it.
            self.model.handle_text(dump_json(incoming.json))
        if self.on_incoming is not None:
            self.on_incoming(incoming)
        self._changed.set()

    async def _ticker(self) -> None:
        try:
            while True:
                self.model.tick()
                await asyncio.sleep(TICK_S)
        except asyncio.CancelledError:
            return

    # -- waiting helpers

    async def wait_for(self, predicate: Callable[[Any], bool], timeout: float = 5.0, *,
                       since: int = 0) -> Any:
        """Return the first received message (from index ``since``) matching
        ``predicate``; raise TimeoutError otherwise."""
        deadline = time.monotonic() + timeout
        index = since
        while True:
            while index < len(self.received):
                msg = self.received[index]
                index += 1
                if predicate(msg):
                    return msg
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("timed out waiting for a message")
            self._changed.clear()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._changed.wait(), remaining)

    async def wait_json(self, t: str, timeout: float = 5.0, *, since: int = 0, **fields: Any) -> JsonDict:
        def match(msg: Any) -> bool:
            return isinstance(msg, dict) and msg.get("t") == t and all(msg.get(k) == v for k, v in fields.items())
        return await self.wait_for(match, timeout, since=since)

    def count(self, t: str) -> int:
        return sum(1 for m in self.received if isinstance(m, dict) and m.get("t") == t)

    def mark(self) -> int:
        return len(self.received)

    # -- device input

    def press(self, key: str) -> None:
        self.model.press(key)

    def select_down(self) -> None:
        self.model.select_down()

    def select_up(self) -> None:
        self.model.select_up()

    def tap(self, x: int, y: int) -> None:
        self.model.tap(x, y)

    def long_press(self) -> None:
        self.model.long_press()

    def mic_frame(self, pcm: bytes, encoder: A.AdpcmEncoder | None = None) -> None:
        self.model.mic_frame(pcm, encoder)

    def send_raw(self, msg: Any) -> None:
        """Send something the model would never send (for conformance tests)."""
        self._outbox.put_nowait(msg)

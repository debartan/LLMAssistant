"""A link wrapper that makes a WebSocket behave like a slow, fragmenting
BLE connection: every message is cut into the real GATT fragments
(``transport.ble_framing``), each fragment costs its bytes plus the ATT and
link-layer overhead at a limited byte rate, plus latency and jitter, in both
directions. The radio is serial per direction (a message leaves only once
the previous one has), the propagation delay is pipelined (messages in
flight do not wait for each other) and delivery keeps the sending order, as
a real BLE link does. A sender waits for its transmission slot, not for
the propagation. Control messages larger than the reassembly buffer are
refused, as a real device would; every outgoing message is also run through
a real ``Reassembler`` so the framing round-trips exactly."""

from __future__ import annotations

import asyncio
import contextlib
import random
from dataclasses import dataclass, field
from typing import Any, AsyncIterator

from pocket_brain.protocol import ble as B
from pocket_brain.protocol import limits as L
from pocket_brain.transport.base import Incoming, Link, LinkClosed, dump_json
from pocket_brain.transport.ble_framing import Reassembler, fragment

LL_OVERHEAD_BYTES = 7      # link-layer and L2CAP framing per PDU, roughly
SLEEP_FLOOR_S = 0.002      # waits shorter than this just yield


@dataclass
class ShimStats:
    sent: int = 0
    fragments_sent: int = 0
    max_fragments: int = 0
    refused: int = 0
    bytes_sent: int = 0
    sizes: list[int] = field(default_factory=list)


class BleShim:
    """Wraps a ``Link``; the wrapped object is itself a ``Link``."""

    def __init__(self, inner: Link, *, mtu: int = L.BLE_MTU, rate_kbps: float = 150.0,
                 latency_ms: float = 20.0, jitter_ms: float = 0.0, seed: int = 1) -> None:
        self.inner = inner
        self.mtu = max(B.MIN_MTU, mtu)
        self.rate_bps = max(1.0, rate_kbps * 1000.0)
        self.latency = latency_ms / 1000.0
        self.jitter = jitter_ms / 1000.0
        self.rng = random.Random(seed)
        self.stats = ShimStats()
        self._tx_free_at = 0.0
        self._rx_free_at = 0.0
        self._tx_deliver_at = 0.0
        self._rx_deliver_at = 0.0
        self._in_queue: asyncio.Queue[tuple[float, Incoming | None]] = asyncio.Queue()
        self._out_queue: asyncio.Queue[tuple[float, str, Any]] = asyncio.Queue()
        self._pump: asyncio.Task[None] | None = None
        self._tx_worker: asyncio.Task[None] | None = None
        self._tx_error: Exception | None = None
        self._counters = {B.CHANNEL_CTRL: 0, B.CHANNEL_AUDIO: 0}
        self._check = {B.CHANNEL_CTRL: Reassembler(), B.CHANNEL_AUDIO: Reassembler()}

    @property
    def peer(self) -> str:
        return f"ble-shim({self.inner.peer})"

    # -- framing and cost

    def _frame(self, channel: int, data: bytes, direction: str) -> list[bytes]:
        """Cut ``data`` exactly as the GATT transport would and, for
        outgoing messages, prove it reassembles to the same bytes."""
        frags = fragment(channel, data, self.mtu, self._counters[channel])
        self._counters[channel] = (self._counters[channel] + len(frags)) % B.COUNTER_MOD
        if direction == "tx":
            events = [e for f in frags for e in self._check[channel].feed(f)]
            assert len(events) == 1 and events[0].kind == "message" and events[0].data == data, "framing round trip"
        self.stats.fragments_sent += len(frags)
        self.stats.max_fragments = max(self.stats.max_fragments, len(frags))
        return frags

    def _cost(self, frags: list[bytes]) -> float:
        return sum(len(f) + B.ATT_HEADER_BYTES + LL_OVERHEAD_BYTES for f in frags) * 8 / self.rate_bps

    def _slot(self, frags: list[bytes], direction: str) -> tuple[float, float]:
        """Book the radio for ``frags``: returns when the last fragment has
        left (the sender's slot) and when the peer has the message."""
        loop = asyncio.get_running_loop()
        now = loop.time()
        free_attr = "_tx_free_at" if direction == "tx" else "_rx_free_at"
        deliver_attr = "_tx_deliver_at" if direction == "tx" else "_rx_deliver_at"
        free_at = max(now, getattr(self, free_attr)) + self._cost(frags)
        setattr(self, free_attr, free_at)
        deliver_at = max(free_at + self.latency + self.rng.uniform(0, self.jitter), getattr(self, deliver_attr))
        setattr(self, deliver_attr, deliver_at)
        return free_at, deliver_at

    @staticmethod
    async def _sleep_until(when: float) -> None:
        wait = when - asyncio.get_running_loop().time()
        if wait > SLEEP_FLOOR_S:
            await asyncio.sleep(wait)
        else:
            await asyncio.sleep(0)      # a timed sleep costs ~15 ms on Windows; the slot bookkeeping stays exact

    # -- outgoing

    async def send_json(self, msg: dict[str, Any]) -> None:
        data = dump_json(msg).encode("utf-8")
        size = len(data)
        self.stats.sent += 1
        self.stats.sizes.append(size)
        if size > L.BLE_REASSEMBLY_BYTES:
            self.stats.refused += 1
            raise LinkClosed(f"control message of {size} bytes exceeds the BLE reassembly buffer")
        self.stats.bytes_sent += size
        await self._transmit(self._frame(B.CHANNEL_CTRL, data, "tx"), "json", msg)

    async def send_audio(self, data: bytes) -> None:
        self.stats.sent += 1
        self.stats.bytes_sent += len(data)
        await self._transmit(self._frame(B.CHANNEL_AUDIO, bytes(data), "tx"), "audio", bytes(data))

    async def _transmit(self, frags: list[bytes], kind: str, payload: Any) -> None:
        if self._tx_error is not None:
            raise LinkClosed(str(self._tx_error))
        free_at, deliver_at = self._slot(frags, "tx")
        self._out_queue.put_nowait((deliver_at, kind, payload))
        if self._tx_worker is None:
            self._tx_worker = asyncio.create_task(self._pump_out())
        await self._sleep_until(free_at)
        if self._tx_error is not None:
            raise LinkClosed(str(self._tx_error))

    async def _pump_out(self) -> None:
        try:
            while True:
                deliver_at, kind, payload = await self._out_queue.get()
                try:
                    if self._tx_error is None:
                        await self._sleep_until(deliver_at)
                        if kind == "json":
                            await self.inner.send_json(payload)
                        else:
                            await self.inner.send_audio(payload)
                except LinkClosed as exc:
                    self._tx_error = exc
                finally:
                    self._out_queue.task_done()
        except asyncio.CancelledError:
            pass

    # -- incoming

    def __aiter__(self) -> AsyncIterator[Incoming]:
        if self._pump is None:
            self._pump = asyncio.create_task(self._pump_in())
        return self

    async def _pump_in(self) -> None:
        try:
            async for incoming in self.inner:
                if incoming.audio is not None:
                    channel, data = B.CHANNEL_AUDIO, incoming.audio
                elif incoming.json is not None:
                    channel, data = B.CHANNEL_CTRL, dump_json(incoming.json).encode("utf-8")
                else:
                    channel, data = B.CHANNEL_CTRL, (incoming.raw or "").encode("utf-8")
                if channel == B.CHANNEL_CTRL and len(data) > L.BLE_REASSEMBLY_BYTES:
                    self.stats.refused += 1
                    continue
                free_at, deliver_at = self._slot(self._frame(channel, data, "rx"), "rx")
                self._in_queue.put_nowait((deliver_at, incoming))
                await self._sleep_until(free_at)         # the peer's radio is busy until then
        except (LinkClosed, asyncio.CancelledError):
            pass
        finally:
            self._in_queue.put_nowait((0.0, None))

    async def __anext__(self) -> Incoming:
        deliver_at, item = await self._in_queue.get()
        if item is None:
            raise StopAsyncIteration
        await self._sleep_until(deliver_at)
        return item

    async def close(self) -> None:
        if self._pump is not None:
            self._pump.cancel()
            with contextlib.suppress(BaseException):
                await self._pump
        if self._tx_worker is not None:
            # Let what was already handed to the radio leave, as a graceful close does.
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._out_queue.join(), self.latency + self.jitter + 1.0)
            self._tx_worker.cancel()
            with contextlib.suppress(BaseException):
                await self._tx_worker
        await self.inner.close()

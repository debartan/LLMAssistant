"""Time for the brain: a real clock and a fake one for tests.

Everything that waits or paces (keepalive, session expiry, audio pacing)
goes through a ``Clock`` so tests can advance virtual time instead of
sleeping. The fake clock also serves the simulator's ``DeviceModel``, which
only needs ``now_ms()``.
"""

from __future__ import annotations

import asyncio
import heapq
import itertools
import time
from typing import Protocol, runtime_checkable

from pocket_sim.device_model import FakeClock as _DeviceFakeClock


@runtime_checkable
class Clock(Protocol):
    def monotonic(self) -> float: ...        # seconds

    def now_ms(self) -> int: ...

    async def sleep(self, seconds: float) -> None: ...


class RealClock:
    def monotonic(self) -> float:
        return time.monotonic()

    def now_ms(self) -> int:
        return int(time.monotonic() * 1000)

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(max(0.0, seconds))


class FakeClock(_DeviceFakeClock):
    """Virtual time. ``advance(ms)`` moves it and wakes every ``sleep`` whose
    deadline has passed. Waking happens on the next loop iteration, so tests
    follow an ``advance`` with ``await asyncio.sleep(0)`` (see ``settle``)."""

    def __init__(self, start_ms: int = 0) -> None:
        super().__init__(start_ms)
        self._waiters: list[tuple[int, int, asyncio.Future[None]]] = []
        self._seq = itertools.count()

    def monotonic(self) -> float:
        return self._now / 1000.0

    async def sleep(self, seconds: float) -> None:
        if seconds <= 0:
            await asyncio.sleep(0)
            return
        deadline = self._now + int(round(seconds * 1000))
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        heapq.heappush(self._waiters, (deadline, next(self._seq), fut))
        await fut

    def advance(self, ms: int) -> None:
        self._now += ms
        while self._waiters and self._waiters[0][0] <= self._now:
            _, _, fut = heapq.heappop(self._waiters)
            if not fut.done():
                fut.set_result(None)

    @property
    def pending_sleeps(self) -> int:
        return len(self._waiters)


async def settle(rounds: int = 5) -> None:
    """Let every ready task run; call after ``FakeClock.advance``."""
    for _ in range(rounds):
        await asyncio.sleep(0)

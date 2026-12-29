"""Pomodoro: a focus timer that needs nothing but ``AppContext``.

Pick a preset, watch a progress meter drain, press to pause or resume, long
press to reset, back asks before leaving a running timer. When a phase ends
the device toasts, says "Time's up", and the next phase starts.
"""

from __future__ import annotations

import asyncio
from typing import Any

from ..screens import Item, ListScreen, MeterScreen
from .base import App, register

PRESETS: list[tuple[str, int, int]] = [        # label, focus minutes, break minutes
    ("25 + 5", 25, 5),
    ("50 + 10", 50, 10),
    ("15 + 3", 15, 3),
]


def mmss(seconds: int) -> str:
    seconds = max(0, seconds)
    return f"{seconds // 60:02d}:{seconds % 60:02d}"


@register
class PomodoroApp(App):
    id = "pomodoro"
    title = "Pomodoro"
    description = "Focus timer with breaks"

    async def on_start(self) -> None:
        self.focus_s = self.break_s = 0
        self.phase = "focus"
        self.total = self.remaining = 0
        self.running = False
        self.meter: MeterScreen | None = None
        self._ticker: asyncio.Task[Any] | None = None
        items = [Item(id=f"preset{i}", label=label, value="min", data=(f, b)) for i, (label, f, b) in enumerate(PRESETS)]
        self.menu = ListScreen(self.title, items, on_select=self._pick)
        await self.ctx.show(self.menu)
        await self.ctx.status(text="Pomodoro")

    async def on_resume(self) -> None:
        await self.ctx.status(text="Pomodoro")

    async def on_stop(self) -> None:
        self.running = False                          # the ticker task is cancelled after this

    # ----------------------------------------------------------- phases

    async def _pick(self, screen: ListScreen, index: int, item: Item) -> None:
        self.focus_s, self.break_s = (int(m) * 60 for m in item.data)
        self._stop_ticker()                           # never two tickers
        meter = self.meter = MeterScreen(self.title, mode="progress", on_key=self._key)
        self._begin("focus")
        await self.ctx.show(meter)
        await self.ctx.status(busy=True)
        self._ticker = self.ctx.spawn(self._tick(meter))

    def _stop_ticker(self) -> None:
        task, self._ticker = self._ticker, None
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()

    def _begin(self, phase: str) -> None:
        self.phase = phase
        self.total = self.remaining = self.focus_s if phase == "focus" else self.break_s
        self.running = True
        if self.meter is not None:
            self.meter.label, self.meter.value, self.meter.text = self._label(), 100, mmss(self.remaining)

    def _label(self) -> str:
        name = "Focus" if self.phase == "focus" else "Break"
        return name if self.running else f"{name} (paused)"

    async def _tick(self, meter: MeterScreen) -> None:
        while self.meter is meter:
            await self.ctx.clock.sleep(1)
            if self.meter is not meter:               # reset or left while we slept
                return
            if not self.running:
                continue
            self.remaining -= 1
            if self.remaining > 0:
                await meter.set(value=100 * self.remaining // max(1, self.total), text=mmss(self.remaining))
                continue
            ended = self.phase
            self._begin("break" if ended == "focus" else "focus")
            await meter.set(value=100, label=self._label(), text=mmss(self.remaining))
            await self.ctx.toast("Time's up" if ended == "focus" else "Break over")
            await self.ctx.speaker.say("Time's up. Take a break." if ended == "focus" else "Break over. Back to focus.")

    # ------------------------------------------------------------ input

    async def _key(self, screen: MeterScreen, key: str) -> bool:
        if key == "select":
            self.running = not self.running
            await screen.set(label=self._label())
            return True
        if key == "long":
            if await self.ctx.popup("Reset the timer?", ok="Reset", cancel="Keep going") == "ok":
                await self._leave()
            return True
        if key == "back":
            if not self.running:
                await self._leave()
                return True
            if await self.ctx.popup("Leave the running timer?", ok="Leave", cancel="Stay") == "ok":
                await self._leave()
            return True
        return False

    async def _leave(self) -> None:
        self.running = False
        self.meter = None                             # ends the ticker loop
        self._stop_ticker()                           # even one asleep or mid-speech
        await self.ctx.status(busy=False)
        await self.ctx.pop()                          # back to the presets


__all__ = ["PomodoroApp", "PRESETS", "mmss"]

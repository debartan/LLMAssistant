"""The app side of the brain.

An ``App`` lives on the app stack of one session. It shows screens through
its ``AppContext`` and receives input events, microphone frames and device
changes. Apps never touch the link, the protocol or the session directly:
everything goes through the context, so the same app code will later run
against the Android brain's session.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Awaitable, ClassVar, Coroutine

from ..screens import Item, Popup, Screen

if TYPE_CHECKING:  # avoid an import cycle at runtime
    from ..audio_out import Speaker
    from ..clock import Clock
    from ..device import DeviceInfo
    from ..services import Services
    from ..session import Session


@dataclass
class Event:
    """An input event the screen did not consume itself."""

    kind: str                    # select, key, tap, ptt, popup
    sid: int | None = None
    idx: int | None = None
    id: str | None = None
    key: str | None = None
    x: int | None = None
    y: int | None = None
    state: str | None = None
    stream: int | None = None
    item: Item | None = None
    pid: int | None = None
    result: str | None = None


@dataclass
class MicFrame:
    stream: int
    seq: int
    pcm: bytes                   # 16 kHz PCM16, already decoded
    fmt: str = "pcm16"


class App:
    """Subclass, set ``id`` and ``title``, show a screen in ``on_start``."""

    id: ClassVar[str] = ""
    title: ClassVar[str] = ""
    description: ClassVar[str] = ""

    def __init__(self, ctx: "AppContext") -> None:
        self.ctx = ctx
        self.log = logging.getLogger(f"app.{self.id}")

    async def on_start(self) -> None:
        """Called once after the app is opened; must show a screen."""

    async def on_resume(self) -> None:
        """A child app closed or the link came back; the top screen was re-shown."""

    async def on_stop(self) -> None:
        """Called when the app closes; spawned tasks are cancelled afterwards."""

    async def on_event(self, ev: Event) -> None:
        """Fallback for events without a screen callback."""

    async def on_audio(self, frame: MicFrame) -> None:
        """Microphone frames of a capture this app owns.

        Frames of a device push-to-talk capture arrive on the app's worker,
        in order after the ``ev.ptt`` start callback and before the stop.
        Frames of a capture opened with ``mic_start`` are delivered as they
        arrive, even while another callback of this app is awaiting (a
        popup, for example): be ready before calling ``mic_start`` and keep
        this hook non-blocking (no network awaits)."""

    async def on_link_down(self) -> None:
        """The connection was lost; tasks tagged "link" are cancelled after this."""

    async def on_device_change(self, device: "DeviceInfo") -> None:
        """Settings or battery changed on the device."""


class AppContext:
    """What an app may use. One per app instance."""

    def __init__(self, session: "Session", app_cls: type[App]) -> None:
        self._session = session
        self._app_cls = app_cls
        self.app: App | None = None
        self.log = logging.getLogger(f"app.{app_cls.id}")

    # -- device and services

    @property
    def device(self) -> "DeviceInfo":
        assert self._session.device is not None
        return self._session.device

    @property
    def services(self) -> "Services":
        return self._session.services

    @property
    def clock(self) -> "Clock":
        return self._session.clock

    @property
    def speaker(self) -> "Speaker":
        return self._session.speaker

    @property
    def connected(self) -> bool:
        return self._session.connected

    # -- screens and overlays

    async def show(self, screen: Screen, replace: bool = False) -> Screen:
        assert self.app is not None
        await self._session.show(screen, self.app, replace=replace)
        return screen

    async def pop(self) -> None:
        await self._session.pop()

    async def popup(self, text: str, *, ok: str = "OK", cancel: str | None = "Cancel",
                    timeout_ms: int | None = None) -> str:
        """Confirm dialog; returns ok, cancel, back or timeout. Blocks every
        other callback of this app until answered (frames of a brain-started
        capture still flow, see ``App.on_audio``)."""
        return await self._session.popup(Popup(text=text, kind="confirm", ok=ok, cancel=cancel,
                                               timeout_ms=timeout_ms, owner=self.app))

    async def toast(self, text: str, timeout_ms: int = 1500) -> None:
        await self._session.toast(text, timeout_ms)

    async def status(self, text: str | None = None, busy: bool | None = None) -> None:
        await self._session.status_set(text=text, busy=busy)

    # -- apps

    async def open(self, app_id: str) -> None:
        await self._session.open_app(app_id)

    async def close(self) -> None:
        assert self.app is not None
        await self._session.close_app(self.app)

    # -- audio

    async def mic_start(self, fmt: str | None = None, max_s: float | None = None) -> int:
        """Start a brain-side capture; frames beyond ``max_s`` seconds of
        audio (default ``DEFAULT_BRAIN_CAPTURE_S``) are dropped."""
        assert self.app is not None
        return await self._session.mic_start(self.app, fmt, max_s)

    async def mic_stop(self) -> None:
        await self._session.mic_stop()

    async def set_device_settings(self, **changes: Any) -> None:
        """Ask the device to change brightness, volume or input_mode."""
        await self._session.set_device_settings(**changes)

    # -- tasks

    def spawn(self, coro: Coroutine[Any, Any, Any], tag: str | None = None) -> "asyncio.Task[Any]":
        assert self.app is not None
        return self._session.spawn(self.app, coro, tag)


# ------------------------------------------------------------- registry

_APPS: dict[str, type[App]] = {}


def register(cls: type[App]) -> type[App]:
    if not cls.id:
        raise ValueError(f"{cls.__name__} must set an id")
    if cls.id in _APPS:
        raise ValueError(f"app {cls.id!r} registered twice")
    _APPS[cls.id] = cls
    return cls


def registered_apps() -> list[type[App]]:
    return list(_APPS.values())


def app_class(app_id: str) -> type[App] | None:
    return _APPS.get(app_id)


__all__ = ["App", "AppContext", "Event", "MicFrame", "register", "registered_apps", "app_class"]

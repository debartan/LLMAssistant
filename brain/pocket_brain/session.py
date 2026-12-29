"""One ``Session`` per device: the brain half of PROTOCOL.md.

The session owns the link, the device info, the app stack, the screen
stack, the status bar, the pending popup, the speaker and the microphone
capture. It routes every incoming message, enforces the limits on every
outgoing one, and survives a reconnect (section 8): a device that comes
back with the session token gets its screen re-shown from the model.

Concurrency rules worth knowing:

- ``attach`` and ``detach`` run under one lock, so a reconnect that arrives
  while the apps are still handling the previous drop waits for them.
- An app's spawned tasks are cancelled when the app closes, except the task
  that is performing the close itself: it finishes the teardown (re-show,
  ``on_resume`` of the app below) and is cancelled afterwards.
- A ``screen.show`` that the device cannot take (too big) never drops the
  connection: the stacks are reset and the launcher is shown instead.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import logging
import secrets
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Coroutine

from . import __version__
from .apps.base import App, AppContext, Event, MicFrame, app_class
from .apps.launcher import LauncherApp
from .audio_out import Speaker
from .clock import Clock
from .device import DeviceInfo
from .protocol import audio as A
from .protocol import limits as L
from .protocol import messages as M
from .protocol.messages import ProtocolError
from .screens import Popup, Screen, StatusBar, call_maybe_async
from .services import Services
from .transport.base import AudioProfile, Incoming, Link, LinkClosed, dump_json

log = logging.getLogger(__name__)

JsonDict = dict[str, Any]

_BYTES_PER_S = L.SAMPLE_RATE * L.BYTES_PER_SAMPLE
# How long a teardown waits for a cancelled app task to finish its cleanup
# before giving up on it (real seconds; a well-behaved task takes milliseconds).
REAP_TIMEOUT_S = 3.0


@dataclass
class Capture:
    stream: int
    fmt: str
    owner: App
    source: str                       # "ptt" or "brain"
    screen: Screen | None = None      # the screen the ev.ptt start was routed to
    max_bytes: int = L.MAX_PTT_CAPTURE_S * _BYTES_PER_S
    stopped_at: float | None = None   # clock seconds when stop arrived (grace period)
    frames: int = 0
    bytes: int = 0                    # decoded PCM accepted so far
    overflowed: bool = False


@dataclass
class AudioParams:
    mic: str | None = "pcm16"
    spk: str | None = "pcm16"
    rate: int = L.SAMPLE_RATE
    chunk_ms: int = L.DEFAULT_CHUNK_MS
    preroll_ms: int = L.DEFAULT_PREROLL_MS
    ahead_ms: int = L.DEFAULT_AHEAD_MS

    def to_dict(self) -> JsonDict:
        return {"mic": self.mic, "spk": self.spk, "rate": self.rate, "chunk_ms": self.chunk_ms,
                "preroll_ms": self.preroll_ms, "ahead_ms": self.ahead_ms}


class _Worker:
    """Runs one app's callbacks one after another, off the link pump, so a
    callback may await a popup answer without blocking message handling."""

    def __init__(self, session: "Session", app: App) -> None:
        self.session = session
        self.app = app
        self.queue: asyncio.Queue[Coroutine[Any, Any, Any] | None] = asyncio.Queue()
        self.task = asyncio.create_task(self._run())

    async def _run(self) -> None:
        while True:
            item = await self.queue.get()
            if item is None:
                return
            await self.session._guard(self.app, item)

    def submit(self, coro: Coroutine[Any, Any, Any]) -> None:
        if self.task.done():
            coro.close()
            return
        self.queue.put_nowait(coro)

    def stop(self) -> None:
        """Stop after the current callback when called from inside it."""
        while not self.queue.empty():
            item = self.queue.get_nowait()
            if item is not None:
                item.close()
        if asyncio.current_task() is self.task:
            self.queue.put_nowait(None)
        else:
            self.task.cancel()


class Session:
    """See the module docstring. Create through ``SessionRegistry``."""

    def __init__(self, dev: str, services: Services, *, brain_name: str | None = None) -> None:
        self.dev = dev
        self.services = services
        self.clock: Clock = services.clock
        self.brain_name = brain_name or f"pocket-brain {__version__}"
        self.token = self._new_token()
        self.device: DeviceInfo | None = None
        self.link: Link | None = None
        self.connected = False
        self.audio = AudioParams()

        self.status = StatusBar()
        self.apps: list[App] = []
        self.screens: list[Screen] = []
        self.pending_popup: Popup | None = None
        self.capture: Capture | None = None

        self._sid = 0
        self._pid = 0
        self._stream = L.BRAIN_STREAM_MIN - 1
        self._send_lock = asyncio.Lock()
        self._lifecycle = asyncio.Lock()          # serialises attach and detach
        self._closers: set[asyncio.Task[Any]] = set()
        self._tasks: dict[int, list[tuple[str | None, asyncio.Task[Any]]]] = {}
        self._workers: dict[int, _Worker] = {}
        self._keepalive_task: asyncio.Task[None] | None = None
        self.last_rx = self.clock.monotonic()
        self._rx_event = asyncio.Event()          # set (and replaced) on every inbound message or link loss
        self._time_sent_at = self.clock.monotonic()    # when time/tz last went to the device
        self._time_tz = 0                              # tz_offset_min last sent
        self.speaker = Speaker(self.send, self.send_audio, self.clock, next_stream=self.next_stream,
                               tts=services.tts)
        self.stats: dict[str, int] = {"rx_json": 0, "rx_audio": 0, "tx_json": 0, "tx_audio": 0,
                                      "stale_events": 0, "dropped_audio": 0, "errors_rx": 0}

    @staticmethod
    def _new_token() -> str:
        return "s-" + secrets.token_hex(3)

    def new_token(self) -> None:
        self.token = self._new_token()

    # ------------------------------------------------------------ outbound

    async def send(self, msg: M.Message) -> None:
        """Validate, enforce the device's size cap, send. Silently dropped
        while no link is attached (screens may update while disconnected)."""
        if not self.connected or self.link is None:
            return
        msg.validate()
        payload = msg.to_dict()
        M.encode_dict(payload, max_bytes=self.device.max_msg if self.device else L.MAX_JSON_BYTES)
        try:
            async with self._send_lock:
                await self.link.send_json(payload)
        except LinkClosed:
            self.connected = False
            return
        self.stats["tx_json"] += 1

    async def send_audio(self, data: bytes) -> None:
        if not self.connected or self.link is None:
            return
        try:
            async with self._send_lock:
                await self.link.send_audio(data)
        except LinkClosed:
            self.connected = False
            return
        self.stats["tx_audio"] += 1

    def next_sid(self) -> int:
        self._sid = self._sid % 65535 + 1
        return self._sid

    def next_pid(self) -> int:
        self._pid = self._pid % 65535 + 1
        return self._pid

    def next_stream(self) -> int:
        self._stream = self._stream + 1 if self._stream < L.BRAIN_STREAM_MAX else L.BRAIN_STREAM_MIN
        return self._stream

    # ----------------------------------------------------- link lifecycle

    async def attach(self, link: Link, hello: M.Hello, resumed: bool) -> bool:
        """A device connected (or reconnected). Sends welcome, status, screen.
        Returns False when the link was not kept."""
        async with self._lifecycle:
            old = self.link
            if old is not None and old is not link:
                # The device came back before the old link noticed the drop (a
                # reconnect storm, a BLE link that times out late). Take the new
                # link first so the old pump's detach is recognised as stale, then
                # give the apps the same link-down they would get for a plain
                # drop. The old link is closed in the background: a half-open
                # socket's close handshake must not delay the welcome.
                self.link = link
                await self._link_lost()
                self._close_in_background(old)
            if self.device is None:
                self.device = DeviceInfo.from_hello(hello)
            else:
                self.device.update_from_hello(hello)
            self.link = link
            self.connected = True
            self.last_rx = self.clock.monotonic()
            self._negotiate_audio()
            tz = self._tz_offset_min()
            await self.send(M.Welcome(
                proto=L.PROTO_VERSION, brain=self.brain_name, session=self.token, resumed=resumed,
                time=int(time.time()), tz_offset_min=tz,
                audio=self.audio.to_dict(), keepalive_s=self.services.settings.keepalive_s, features=[],
            ))
            self._time_sent_at = self.clock.monotonic()
            self._time_tz = tz
            self._keepalive_task = asyncio.create_task(self._keepalive_watchdog(link))
            if resumed and self.screens:
                await self.send(self.status.full())
                if await self._reshow_top():
                    await self._resend_popup()
                    if self.apps:
                        self._submit(self.apps[-1], self.apps[-1].on_resume())
            else:
                await self._reset_stacks()
                await self.send(self.status.full())
                await self._open_launcher()
            return True

    def _close_in_background(self, link: Link) -> None:
        async def close_quietly() -> None:
            with contextlib.suppress(Exception):
                await link.close()

        task = asyncio.create_task(close_quietly())
        self._closers.add(task)                   # keep a reference; tasks are weakly held
        task.add_done_callback(self._closers.discard)

    async def pump(self, link: Link | None = None) -> None:
        """Read from ``link`` until it closes."""
        link = link or self.link
        assert link is not None
        try:
            async for incoming in link:
                if self.link is not link:
                    break                           # replaced by a newer connection
                await self._dispatch(incoming)
        except LinkClosed:
            pass
        finally:
            await self.detach(link)

    async def detach(self, link: Link | None = None) -> None:
        """The link is gone: section 8 brain side. With ``link`` given, a
        detach for a connection that was already replaced is ignored."""
        async with self._lifecycle:
            if link is not None and self.link is not None and self.link is not link:
                return
            if not self.connected and self.link is None:
                return
            self.link = None
            await self._link_lost()

    async def _link_lost(self) -> None:
        """Everything that must happen when a connection ends, whether or
        not another one has already taken its place."""
        self.connected = False
        self._rx_happened()                       # wake a probe waiting on this link
        if self._keepalive_task is not None:
            self._keepalive_task.cancel()
            self._keepalive_task = None
        self.speaker.reset()
        self.capture = None
        popup = self.pending_popup
        if popup is not None:
            # The device discarded its overlay with the link: a toast is
            # dropped, a question is answered "back" so the app moves on (it
            # may re-ask from on_resume). Popups raised while disconnected are
            # re-sent on resume.
            self.pending_popup = None
            if popup.result is not None and not popup.result.done():
                popup.result.set_result("back")
        # Only the "link" tasks that exist now are cancelled after on_link_down:
        # anything an app starts afterwards belongs to the next connection.
        doomed = {id(app): [t for tag, t in self._tasks.get(id(app), []) if tag == "link"] for app in self.apps}
        for app in list(self.apps):
            await self._guard(app, app.on_link_down(), close_on_error=False)
            for task in doomed.get(id(app), []):
                if not task.done():
                    task.cancel()
        # Their cleanup runs now, not whenever the loop gets to it: a chat turn
        # cancelled mid-transcription closes its STT stream in its except
        # clause, and nothing of this connection may still be running when
        # the detach returns (a resume, an expiry or the brain's shutdown
        # follows it).
        await self._reap_tasks([t for tasks in doomed.values() for t in tasks])

    async def _reap_tasks(self, tasks: list[asyncio.Task[Any]]) -> None:
        """Wait for cancelled app tasks to finish their cleanup. The current
        task is skipped (it is doing the teardown); a task that ignores its
        cancellation is given REAP_TIMEOUT_S and then logged, so a stuck app
        cannot hold the session's lifecycle lock forever."""
        current = asyncio.current_task()
        pending = {t for t in tasks if t is not current and not t.done()}
        if not pending:
            return
        _done, late = await asyncio.wait(pending, timeout=REAP_TIMEOUT_S)
        for task in late:
            log.warning("%s: task %s still running %.0f s after its cancellation", self.dev, task.get_name(),
                        REAP_TIMEOUT_S)

    async def shutdown(self) -> None:
        """The session expired or the brain is stopping: stop everything."""
        await self.detach()
        await self._reset_stacks()

    async def _keepalive_watchdog(self, link: Link) -> None:
        keepalive = max(1, self.services.settings.keepalive_s)
        try:
            while self.connected and self.link is link:
                await self.clock.sleep(keepalive)
                if self.link is not link:
                    return                          # a newer connection took over
                now = self.clock.monotonic()
                silence = now - self.last_rx
                if silence >= keepalive * L.KEEPALIVE_MISSES:
                    log.warning("%s: no message for %.0f s, closing the link", self.dev, silence)
                    self.connected = False
                    await link.close()
                    return
                # Section 2: time goes out again every 24 h and when the zone changes.
                tz = self._tz_offset_min()
                if tz != self._time_tz or now - self._time_sent_at >= L.TIME_RESEND_S:
                    await self.send(M.Time(time=int(time.time()), tz_offset_min=tz))
                    self._time_sent_at, self._time_tz = now, tz
        except asyncio.CancelledError:
            pass

    @staticmethod
    def _tz_offset_min() -> int:
        offset = datetime.now().astimezone().utcoffset()
        return int(offset.total_seconds() // 60) if offset else 0

    def _rx_happened(self) -> None:
        event, self._rx_event = self._rx_event, asyncio.Event()
        event.set()

    async def probe_link(self, timeout_s: float) -> bool:
        """Ping the current link; True when anything arrives within
        ``timeout_s`` (the link is alive), False when it is dead or silent."""
        link = self.link
        if link is None or not self.connected:
            return False
        arrived = self._rx_event
        await self.send(M.Ping(t_ms=int(self.clock.monotonic() * 1000)))   # LinkClosed -> connected False
        if not self.connected or self.link is not link:
            return False
        waiter = asyncio.ensure_future(arrived.wait())
        timer = asyncio.ensure_future(self.clock.sleep(timeout_s))
        try:
            await asyncio.wait({waiter, timer}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (waiter, timer):
                if not task.done():
                    task.cancel()
                    with contextlib.suppress(BaseException):
                        await task
        return arrived.is_set() and self.connected and self.link is link

    def _negotiate_audio(self) -> None:
        assert self.device is not None
        settings = self.services.settings
        profile = getattr(self.link, "audio_profile", None)
        if profile is None:
            profile = AudioProfile(chunk_ms=settings.chunk_ms, preroll_ms=settings.preroll_ms)
        play_buf = self.device.play_buf_ms
        # Section 6: the send-ahead follows the device's speaker buffer
        # (margin below it, hard cap); the transport's profile and the
        # AUDIO_AHEAD_MS setting can only lower it.
        ahead = L.ahead_ms_for(play_buf, cap=min(profile.ahead_ms, settings.ahead_ms), margin=profile.ahead_margin_ms)
        self.audio = AudioParams(
            mic=self.device.pick_format("mic", profile.prefer), spk=self.device.pick_format("spk", profile.prefer),
            rate=L.SAMPLE_RATE, chunk_ms=profile.chunk_ms, preroll_ms=profile.preroll_ms, ahead_ms=ahead,
        )
        self.speaker.configure(fmt=self.audio.spk or "pcm16", rate=self.audio.rate, chunk_ms=self.audio.chunk_ms,
                               preroll_ms=self.audio.preroll_ms, ahead_ms=self.audio.ahead_ms,
                               play_buf_ms=play_buf)

    # --------------------------------------------------------- app stack

    @property
    def top_app(self) -> App | None:
        return self.apps[-1] if self.apps else None

    @property
    def top_screen(self) -> Screen | None:
        return self.screens[-1] if self.screens else None

    def is_top(self, screen: Screen) -> bool:
        return self.screens[-1] is screen if self.screens else False

    async def _open_launcher(self) -> None:
        await self._start_app(LauncherApp)

    async def _start_app(self, cls: type[App]) -> App:
        ctx = AppContext(self, cls)
        app = cls(ctx)
        ctx.app = app
        self.apps.append(app)
        self._workers[id(app)] = _Worker(self, app)
        self._submit(app, app.on_start())
        await asyncio.sleep(0)
        return app

    def _submit(self, app: App, coro: Coroutine[Any, Any, Any]) -> None:
        worker = self._workers.get(id(app))
        if worker is None:
            coro.close()
            return
        worker.submit(coro)

    def _stop_worker(self, app: App) -> list[asyncio.Task[Any]]:
        """Stop the app's worker; returns its task (to reap) when there was one."""
        worker = self._workers.pop(id(app), None)
        if worker is None:
            return []
        worker.stop()
        return [worker.task]

    async def open_app(self, app_id: str) -> None:
        cls = app_class(app_id)
        if cls is None:
            await self.toast(f"No app {app_id}")
            return
        await self._start_app(cls)

    async def _release_capture(self, app: App) -> None:
        """Forget the capture ``app`` owns. A brain-started capture is also
        stopped on the device: a new screen does not stop one, only
        ``mic.stop`` or a disconnect does (PROTOCOL.md sections 5 and 8).
        Cleared first so frames arriving during the send are dropped."""
        cap = self.capture
        if cap is None or cap.owner is not app:
            return
        self.capture = None
        if cap.source == "brain" and cap.stopped_at is None:
            await self.send(M.MicStop(stream=cap.stream))

    async def _teardown_app(self, app: App) -> bool:
        """Stop ``app`` (already removed from the stack); returns True when
        the caller is one of the app's own tasks and must cancel itself once
        the rest of the teardown is done."""
        await self._release_capture(app)
        await self.speaker.stop()
        await self._guard(app, app.on_stop(), close_on_error=False)
        if self.pending_popup is not None and self.pending_popup.owner is app:
            await self.hide_popup("back")           # no orphan dialog on the device
        self_cancel, cancelled = self._cancel_tasks(app)
        cancelled.extend(self._stop_worker(app))
        await self._reap_tasks(cancelled)
        return self_cancel

    async def close_app(self, app: App) -> None:
        if app not in self.apps:
            return
        if app is self.apps[0]:
            return                                  # the launcher stays
        mine = [s for s in self.screens if s.app is app]
        for s in mine:
            s.unbind()
            self.screens.remove(s)
        self.apps.remove(app)
        self_cancel = await self._teardown_app(app)
        await self._after_pop()
        if self_cancel:
            self._cancel_self()

    async def _after_pop(self) -> None:
        if await self._reshow_top() and self.apps:
            self._submit(self.apps[-1], self.apps[-1].on_resume())

    @staticmethod
    def _cancel_self() -> None:
        """The app's own task performed the teardown: it stops at its next await."""
        task = asyncio.current_task()
        if task is not None:
            task.cancel()

    async def _reset_stacks(self) -> None:
        for app in reversed(list(self.apps)):
            with contextlib.suppress(Exception):
                await app.on_stop()
            _mine, cancelled = self._cancel_tasks(app)
            cancelled.extend(self._stop_worker(app))
            await self._reap_tasks(cancelled)
        for s in self.screens:
            s.unbind()
        self.apps.clear()
        self.screens.clear()
        self.pending_popup = None
        self.capture = None
        self.status = StatusBar()

    # ------------------------------------------------------------ screens

    async def show(self, screen: Screen, app: App, *, replace: bool = False) -> None:
        if replace and self.screens and self.screens[-1].app is app:
            old = self.screens.pop()
            old.unbind()
        screen.bind(self, self.next_sid(), app)
        self.screens.append(screen)
        await self._send_show(screen)

    async def _send_show(self, screen: Screen) -> None:
        assert self.device is not None
        await self.send(screen.to_show(self.device))
        after = getattr(screen, "after_show", None)
        if after is not None:
            await after(self.device)

    async def _reshow_top(self) -> bool:
        """Re-send the top screen with a fresh sid. A show the device cannot
        take never drops the connection: the stacks are reset and the
        launcher shown instead (returns False then)."""
        top = self.top_screen
        if top is None:
            return True
        top.bind(self, self.next_sid(), top.app)
        try:
            await self._send_show(top)
            return True
        except ProtocolError:
            log.exception("%s: cannot re-show %s screen %r; falling back to the launcher",
                          self.dev, top.type, top.title)
            await self._reset_stacks()
            await self.send(self.status.full())
            await self._open_launcher()
            return False

    async def pop(self) -> None:
        if len(self.screens) <= 1:
            return
        screen = self.screens.pop()
        screen.unbind()
        app = screen.app
        self_cancel = False
        if app is not None and not any(s.app is app for s in self.screens):
            if app in self.apps and app is not self.apps[0]:
                self.apps.remove(app)
                self_cancel = await self._teardown_app(app)
        await self._after_pop()
        if self_cancel:
            self._cancel_self()

    # ------------------------------------------------------------- popups

    async def popup(self, popup: Popup) -> str:
        if self.pending_popup is not None:
            await self.hide_popup("cancel")
        popup.pid = self.next_pid()
        popup.result = asyncio.get_running_loop().create_future()
        popup.shown_at = self.clock.monotonic()
        self.pending_popup = popup
        await self.send(popup.to_show())
        if popup.kind == "toast":
            return "ok"
        try:
            return await popup.result
        finally:
            if self.pending_popup is popup:
                self.pending_popup = None

    async def toast(self, text: str, timeout_ms: int = 1500) -> None:
        if self.pending_popup is not None and self.pending_popup.kind != "toast":
            return                                  # never cover a question
        popup = Popup(text=text, kind="toast", timeout_ms=timeout_ms, pid=self.next_pid(),
                      shown_at=self.clock.monotonic())
        self.pending_popup = popup
        await self.send(popup.to_show())

    async def _resend_popup(self) -> None:
        """Section 8: a popup raised while the device was away is shown on
        resume, under a fresh pid; a toast whose time has passed is not."""
        popup = self.pending_popup
        if popup is None:
            return
        if popup.expired(self.clock.monotonic()):
            self.pending_popup = None
            return
        popup.pid = self.next_pid()
        popup.shown_at = self.clock.monotonic()
        await self.send(popup.to_show())

    async def hide_popup(self, result: str = "cancel") -> None:
        popup = self.pending_popup
        if popup is None:
            return
        self.pending_popup = None
        if popup.pid is not None:
            await self.send(M.PopupHide(pid=popup.pid))
        if popup.result is not None and not popup.result.done():
            popup.result.set_result(result)

    async def status_set(self, text: str | None = None, busy: bool | None = None) -> None:
        msg = self.status.diff(text, busy)
        if msg is not None:
            await self.send(msg)

    async def set_device_settings(self, **changes: Any) -> None:
        """Ask the device to change a setting; it echoes ``ev.settings``.
        Values are clamped to what the device can do first, the way the
        device itself would (``DeviceInfo.clamp_settings``), so the echo
        matches what was asked."""
        if self.device is not None:
            changes = self.device.clamp_settings(changes)
        await self.send(M.SettingsSet(**changes))

    # --------------------------------------------------------------- mic

    async def mic_start(self, app: App, fmt: str | None = None, max_s: float | None = None) -> int:
        fmt = fmt or self.audio.mic or "pcm16"
        stream = self.next_stream()
        seconds = L.DEFAULT_BRAIN_CAPTURE_S if max_s is None else max(1.0, float(max_s))
        self.capture = Capture(stream=stream, fmt=fmt, owner=app, source="brain",
                               max_bytes=int(seconds * _BYTES_PER_S))
        await self.send(M.MicStart(stream=stream, fmt=fmt))
        return stream

    async def mic_stop(self) -> None:
        cap = self.capture
        if cap is None or cap.source != "brain":
            return
        cap.stopped_at = self.clock.monotonic()
        await self.send(M.MicStop(stream=cap.stream))

    # -------------------------------------------------------------- tasks

    def spawn(self, app: App, coro: Coroutine[Any, Any, Any], tag: str | None = None) -> asyncio.Task[Any]:
        task = asyncio.create_task(self._guard(app, coro))
        self._tasks.setdefault(id(app), []).append((tag, task))
        task.add_done_callback(lambda t, key=id(app): self._forget_task(key, t))
        return task

    def _forget_task(self, key: int, task: asyncio.Task[Any]) -> None:
        entries = self._tasks.get(key)
        if entries:
            remaining = [(tag, t) for tag, t in entries if t is not task]
            if remaining:
                self._tasks[key] = remaining
            else:
                self._tasks.pop(key, None)

    def _cancel_tasks(self, app: App, tag: str | None = None) -> tuple[bool, list[asyncio.Task[Any]]]:
        """Cancel the app's spawned tasks (all, or those with ``tag``). The
        task calling this is left alone so a teardown it is performing
        completes. Returns whether that task belongs to ``app`` (the caller
        cancels it once the teardown is done) and the tasks cancelled, for
        ``_reap_tasks``."""
        current = asyncio.current_task()
        entries = self._tasks.get(id(app), [])
        keep: list[tuple[str | None, asyncio.Task[Any]]] = []
        cancelled: list[asyncio.Task[Any]] = []
        mine = False
        for t_tag, task in entries:
            if task is current:
                mine = True
                keep.append((t_tag, task))          # its done-callback removes it
            elif tag is None or t_tag == tag:
                task.cancel()
                cancelled.append(task)
            else:
                keep.append((t_tag, task))
        if keep:
            self._tasks[id(app)] = keep
        else:
            self._tasks.pop(id(app), None)          # no entry outlives its app
        return mine, cancelled

    @property
    def live_tasks(self) -> int:
        """Spawned app tasks that have not finished (for diagnostics)."""
        return sum(1 for entries in self._tasks.values() for _, t in entries if not t.done())

    async def _guard(self, app: App, coro: Coroutine[Any, Any, Any], *, close_on_error: bool = True) -> Any:
        """Run app code; an exception never kills the session."""
        try:
            return await coro
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("%s: app %s failed", self.dev, app.id)
            if close_on_error:
                with contextlib.suppress(Exception):
                    await self.toast("Something went wrong")
                if app in self.apps and app is not self.apps[0]:
                    with contextlib.suppress(Exception):
                        await self.close_app(app)
            return None

    # ------------------------------------------------------------ inbound

    async def _dispatch(self, incoming: Incoming) -> None:
        self.last_rx = self.clock.monotonic()
        self._rx_happened()
        if incoming.audio is not None:
            self.stats["rx_audio"] += 1
            await self._dispatch_audio(incoming.audio)
            return
        if incoming.error:
            self.stats["errors_rx"] += 1
            await self.send(M.Error(code="bad_json", msg=(incoming.detail or "not a JSON object")[:80]))
            return
        assert incoming.json is not None
        self.stats["rx_json"] += 1
        size = len(dump_json(incoming.json).encode("utf-8"))
        if size > L.MAX_JSON_BYTES:
            self.stats["errors_rx"] += 1
            await self.send(M.Error(code="too_big", msg=f"{size} > {L.MAX_JSON_BYTES}",
                                    ref=str(incoming.json.get("t", ""))[:24] or None))
            return
        try:
            msg = M.from_dict(incoming.json)
        except ProtocolError as exc:
            self.stats["errors_rx"] += 1
            await self.send(M.Error(code=exc.code, msg=exc.msg[:80], ref=exc.ref))
            return
        await self._dispatch_message(msg)

    async def _dispatch_message(self, msg: M.Message) -> None:
        if isinstance(msg, M.Unknown):
            log.debug("%s: unknown message type %s", self.dev, msg.kind)
            return
        if isinstance(msg, M.Ping):
            await self.send(M.Pong(t_ms=msg.t_ms))
        elif isinstance(msg, (M.Pong, M.Hello, M.Welcome, M.Bye, M.Time)):
            return
        elif isinstance(msg, M.Error):
            log.warning("%s: device error %s: %s (%s)", self.dev, msg.code, msg.msg, msg.ref)
        elif isinstance(msg, M.EvAudio):
            self.speaker.on_report(msg.stream, msg.state, msg.played_ms, msg.buffered_ms)
        elif isinstance(msg, M.EvSettings):
            await self._device_change(settings={k: v for k, v in dict(brightness=msg.brightness, volume=msg.volume,
                                                                       input_mode=msg.input_mode).items()
                                               if v is not None})
        elif isinstance(msg, M.EvBattery):
            await self._device_change(battery={"pct": msg.pct, "charging": msg.charging, "usb": msg.usb})
        elif isinstance(msg, M.EvLocal):
            if self.device is not None:
                self.device.local_screen = msg.screen
            if msg.screen is None and self.screens:
                # The device showed one of its own screens and dropped our
                # updates meanwhile; our model is authoritative, so resync.
                await self.send(self.status.full())
                await self._reshow_top()
        elif isinstance(msg, M.EvPopup):
            await self._on_popup_event(msg)
        elif isinstance(msg, (M.EvSelect, M.EvKey, M.EvTap, M.EvPtt)):
            await self._on_screen_event(msg)
        else:
            log.debug("%s: unhandled %s", self.dev, msg.T)

    async def _device_change(self, *, settings: JsonDict | None = None, battery: JsonDict | None = None) -> None:
        if self.device is None:
            return
        if settings:
            self.device.settings.update(settings)
        if battery:
            self.device.battery.update(battery)
        if self.top_app is not None:
            await self._guard(self.top_app, self.top_app.on_device_change(self.device))

    async def _on_popup_event(self, msg: M.EvPopup) -> None:
        popup = self.pending_popup
        if popup is None or popup.pid != msg.pid:
            self.stats["stale_events"] += 1
            return
        self.pending_popup = None
        if popup.result is not None and not popup.result.done():
            popup.result.set_result(msg.result)

    async def _on_screen_event(self, msg: M.Message) -> None:
        if isinstance(msg, M.EvPtt) and msg.state == "stop":
            cap = self.capture
            if cap is not None and cap.source == "ptt" and cap.stream == msg.stream:
                # A stop is addressed by its stream, not by the screen: it
                # closes the capture it names even when the screen changed
                # under the user's thumb, and it goes to the screen that took
                # the start so the frames and the stop share one worker.
                if cap.stopped_at is None:
                    cap.stopped_at = self.clock.monotonic()
                    if cap.screen is not None:
                        self._submit(cap.owner, self._route_screen_event(cap.screen, cap.owner, msg))
                return
        screen = self.top_screen
        if screen is None or screen.sid != getattr(msg, "sid", None):
            self.stats["stale_events"] += 1
            return
        app = screen.app or self.top_app
        if app is None:
            return
        if isinstance(msg, M.EvPtt) and msg.state == "start":
            # Capture state changes here, before the callback is queued, so
            # frames that arrive right behind the start are owned.
            self.capture = Capture(stream=msg.stream, fmt=self.audio.mic or "pcm16", owner=app, source="ptt",
                                   screen=screen)
        self._submit(app, self._route_screen_event(screen, app, msg))

    async def _route_screen_event(self, screen: Screen, app: App, msg: M.Message) -> None:
        if isinstance(msg, M.EvSelect):
            if await screen.handle_select(msg.idx, msg.id):
                return
            if screen.on_select is not None:
                await call_maybe_async(screen.on_select, screen, msg.idx, None)
            else:
                await app.on_event(Event(kind="select", sid=msg.sid, idx=msg.idx, id=msg.id))
        elif isinstance(msg, M.EvKey):
            if await screen.handle_key(msg.key):
                return
            if msg.key == "back":
                if screen.on_back is not None:
                    await call_maybe_async(screen.on_back, screen)
                    return
                if screen.on_key is not None and await call_maybe_async(screen.on_key, screen, "back"):
                    return
                await self.pop()
                return
            if screen.on_key is not None:
                await call_maybe_async(screen.on_key, screen, msg.key)
            else:
                await app.on_event(Event(kind="key", sid=msg.sid, key=msg.key))
        elif isinstance(msg, M.EvTap):
            if screen.on_tap is not None:
                await call_maybe_async(screen.on_tap, screen, msg.x, msg.y)
            else:
                await app.on_event(Event(kind="tap", sid=msg.sid, x=msg.x, y=msg.y))
        elif isinstance(msg, M.EvPtt):
            if screen.on_ptt is not None:
                await call_maybe_async(screen.on_ptt, screen, msg.state, msg.stream)
            else:
                await app.on_event(Event(kind="ptt", sid=msg.sid, state=msg.state, stream=msg.stream))

    async def _dispatch_audio(self, data: bytes) -> None:
        try:
            header, payload = A.unpack_audio(data)
        except ProtocolError as exc:
            self.stats["errors_rx"] += 1
            await self.send(M.Error(code=exc.code, msg=exc.msg[:80]))
            return
        cap = self.capture
        if cap is None or cap.stream != header.stream:
            self.stats["dropped_audio"] += 1
            return
        if cap.stopped_at is not None and (self.clock.monotonic() - cap.stopped_at) * 1000 > L.LATE_FRAME_GRACE_MS:
            self.stats["dropped_audio"] += 1
            if self.capture is cap:
                self.capture = None
            return
        try:
            pcm = A.decode_from(header.fmt, payload)
        except ProtocolError as exc:
            self.stats["errors_rx"] += 1
            await self.send(M.Error(code=exc.code, msg=exc.msg[:80]))
            return
        cap.bytes += len(pcm)
        if cap.bytes > cap.max_bytes:
            # A stuck push-to-talk or a flood: the capture stays open so the
            # stop and the grace window still work, but nothing more is kept.
            self.stats["dropped_audio"] += 1
            if not cap.overflowed:
                cap.overflowed = True
                log.warning("%s: capture %d exceeded %d s of audio; dropping frames", self.dev, cap.stream,
                            cap.max_bytes // _BYTES_PER_S)
            return
        cap.frames += 1
        frame = MicFrame(stream=header.stream, seq=header.seq, pcm=pcm, fmt=header.fmt_name)
        if cap.source == "brain":
            # The app opened this capture from its own callback, so it is
            # ready: deliver on the pump, so frames keep flowing while a
            # worker callback of the app awaits a popup answer.
            await self._guard(cap.owner, cap.owner.on_audio(frame))
        else:
            # Device push-to-talk: through the worker so frames stay ordered
            # after the ev.ptt start callback that opens the app's STT and
            # before the stop that closes it.
            self._submit(cap.owner, cap.owner.on_audio(frame))


class SessionRegistry:
    """Accepts links, reads the hello, finds or creates the session, keeps
    sessions for ``keep_s`` after a disconnect so a device can resume."""

    def __init__(self, services: Services, *, brain_name: str | None = None, keep_s: float = L.SESSION_KEEP_S,
                 max_sessions: int = L.MAX_SESSIONS) -> None:
        self.services = services
        self.clock = services.clock
        self.brain_name = brain_name
        self.keep_s = keep_s
        self.max_sessions = max(1, max_sessions)
        self.sessions: dict[str, Session] = {}
        self._expiry: dict[str, asyncio.Task[None]] = {}

    async def handle(self, link: Link) -> None:
        """Serve one connection to completion."""
        hello = await self._read_hello(link)
        if hello is None:
            with contextlib.suppress(Exception):
                await link.close()
            return
        if hello.proto != L.PROTO_VERSION:
            await self._bye(link, "proto", [L.PROTO_VERSION])
            return
        expected = self.services.settings.auth_token
        if expected and not hmac.compare_digest((hello.auth or "").encode("utf-8"), expected.encode("utf-8")):
            await self._bye(link, "auth")
            return
        session = self.sessions.get(hello.dev)
        resumed = False
        if session is None:
            if len(self.sessions) >= self.max_sessions and not await self._evict_oldest_idle():
                log.warning("%s: %d sessions live, refusing %s", hello.dev, len(self.sessions), link.peer)
                await self._bye(link, "busy")
                return
            session = Session(hello.dev, self.services, brain_name=self.brain_name)
            self.sessions[hello.dev] = session
        else:
            task = self._expiry.pop(hello.dev, None)
            if task is not None:
                task.cancel()
            token_ok = bool(hello.session) and hello.session == session.token
            if not token_ok and session.connected and session.link is not None:
                # Same device id, no proof it is the same device. Refuse only
                # when the connected link really is alive: a rebooted device's
                # half-open socket answers with a reset or stays silent and is
                # replaced; a stranger costs the real device one ping.
                if await session.probe_link(L.REPLACE_PROBE_S):
                    log.warning("%s: hello from %s without the session token while connected; busy",
                                hello.dev, link.peer)
                    await self._bye(link, "busy")
                    return
            resumed = token_ok and bool(session.screens)
            if not resumed:
                session.new_token()
        log.info("%s connected from %s (fw %s, resumed=%s)", hello.dev, link.peer, hello.fw, resumed)
        try:
            kept = False
            try:
                kept = await session.attach(link, hello, resumed)
            except ProtocolError as exc:
                log.warning("%s: handshake failed: %s", hello.dev, exc)
                await self._error(link, exc.code, exc.msg[:80])
            if kept:
                await session.pump(link)
        finally:
            await session.detach(link)
            if session.link is None and not session.connected:
                log.info("%s disconnected", hello.dev)
                pending = self._expiry.get(hello.dev)
                if self.sessions.get(hello.dev) is session and (pending is None or pending.done()):
                    self._expiry[hello.dev] = asyncio.create_task(self._expire(hello.dev, session))
            else:
                log.info("%s: old connection closed, newer one active", hello.dev)

    @property
    def expiring(self) -> int:
        """Disconnected sessions waiting for their keep time (diagnostics)."""
        return len(self._expiry)

    async def _evict_oldest_idle(self) -> bool:
        """Drop the disconnected session that has waited longest (the expiry
        dict keeps disconnect order). False when every session is live."""
        for dev, timer in list(self._expiry.items()):
            session = self.sessions.get(dev)
            if session is None or session.connected:
                continue
            timer.cancel()
            self._expiry.pop(dev, None)
            del self.sessions[dev]
            await session.shutdown()
            log.info("%s: session evicted, registry full", dev)
            return True
        return False

    async def _expire(self, dev: str, session: Session) -> None:
        try:
            await self.clock.sleep(self.keep_s)
        except asyncio.CancelledError:
            return
        if self._expiry.get(dev) is asyncio.current_task():
            self._expiry.pop(dev, None)             # never leave a finished timer behind
        if self.sessions.get(dev) is session and not session.connected:
            del self.sessions[dev]
            await session.shutdown()
            log.info("%s: session expired", dev)

    async def _read_hello(self, link: Link) -> M.Hello | None:
        recv = asyncio.ensure_future(link.__anext__())
        timer = asyncio.ensure_future(self.clock.sleep(L.HELLO_TIMEOUT_S))
        done, _ = await asyncio.wait({recv, timer}, return_when=asyncio.FIRST_COMPLETED)
        if recv not in done:
            recv.cancel()
            with contextlib.suppress(BaseException):
                await recv
            log.warning("%s: no hello within %s s", link.peer, L.HELLO_TIMEOUT_S)
            return None
        timer.cancel()
        with contextlib.suppress(BaseException):
            await timer
        try:
            incoming = recv.result()
        except (StopAsyncIteration, LinkClosed):
            return None
        if incoming.json is None:
            await self._error(link, "bad_json" if incoming.error else "bad_field", "expected hello")
            return None
        size = len(dump_json(incoming.json).encode("utf-8"))
        if size > L.MAX_JSON_BYTES:                 # section 9 applies to the hello too
            await self._error(link, "too_big", f"{size} > {L.MAX_JSON_BYTES}")
            return None
        try:
            msg = M.from_dict(incoming.json)
        except ProtocolError as exc:
            await self._error(link, exc.code, exc.msg[:80])
            return None
        if not isinstance(msg, M.Hello):
            await self._error(link, "proto", "first message must be hello")
            return None
        max_msg = msg.caps.get("max_msg")
        if isinstance(max_msg, (int, float)) and not isinstance(max_msg, bool) and max_msg < L.TARGET_JSON_BYTES:
            # Below the BLE target not even the welcome fits; refuse before a session exists.
            await self._error(link, "bad_field", f"caps.max_msg {int(max_msg)} below {L.TARGET_JSON_BYTES}")
            return None
        return msg

    async def _error(self, link: Link, code: str, msg: str) -> None:
        with contextlib.suppress(Exception):
            await link.send_json(M.Error(code=code, msg=msg).to_dict())
            await link.close()

    async def _bye(self, link: Link, reason: str, supported: list[int] | None = None) -> None:
        with contextlib.suppress(Exception):
            await link.send_json(M.Bye(reason=reason, supported=supported).to_dict())
            await link.close()

    async def shutdown(self) -> None:
        for task in self._expiry.values():
            task.cancel()
        self._expiry.clear()
        for session in list(self.sessions.values()):
            await session.shutdown()
        self.sessions.clear()


__all__ = ["Session", "SessionRegistry", "Capture", "AudioParams"]

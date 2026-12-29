"""Regression tests for the review findings on the session and registry:
teardown from a failing app task, re-show fallback, serialised link
lifecycle, non-blocking replacement of a stale link, push-to-talk stop by
stream, capture caps, time re-send, hello validation, registry bounds,
same-dev-id takeover, constant-time auth, deep JSON and the paths that had
no test."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from pocket_brain.apps.base import App, Event, register
from pocket_brain.clock import settle
from pocket_brain.protocol import audio as A
from pocket_brain.protocol import limits as L
from pocket_brain.protocol import messages as M
from pocket_brain.screens import Item, ListScreen, TextScreen
from pocket_brain.session import Session, SessionRegistry
from pocket_brain.transport.base import BLE_AUDIO_PROFILE
from pocket_sim.device_model import DEFAULT_CAPS
from tests.conftest import FakeLink, Harness, hello_dict

FRAME = b"\x10\x00" * L.MIC_FRAME_SAMPLES


# ------------------------------------------------------------- fixtures

class SuspendingLink(FakeLink):
    """A link whose sends yield to the loop, as BLE writes and a paused
    WebSocket do. The plain FakeLink never suspends, which hid the
    self-cancel in close_app."""

    async def send_json(self, msg: dict[str, Any]) -> None:
        await asyncio.sleep(0)
        await super().send_json(msg)


class BlockingCloseLink(FakeLink):
    """close() waits for ``gate``: a half-open WebSocket whose close
    handshake sits at close_timeout."""

    def __init__(self) -> None:
        super().__init__()
        self.gate = asyncio.Event()
        self.close_calls = 0

    async def close(self) -> None:
        self.close_calls += 1
        await self.gate.wait()
        await super().close()


class BleLikeLink(FakeLink):
    audio_profile = BLE_AUDIO_PROFILE


async def start_link(registry: SessionRegistry, link: FakeLink, dev: str = "dev-1", **overrides: Any) -> asyncio.Task:
    task = asyncio.create_task(registry.handle(link))
    await settle()
    link.feed_json(hello_dict(dev, **overrides))
    await settle(10)
    return task


async def select(link: FakeLink, item_id: str, rounds: int = 10) -> None:
    show = link.last("screen.show")
    idx = next(i for i, it in enumerate(show["items"]) if it["id"] == item_id)
    link.feed_json({"t": "ev.select", "sid": show["sid"], "idx": idx, "id": item_id})
    await settle(rounds)


@register
class CrashingTaskApp(App):
    """A spawned task of the app fails (a PermissionError from the notes
    store, any ordinary bug): _guard must tear the app down completely."""

    id = "crashtask"
    title = "Crash task"
    gate: asyncio.Event | None = None

    async def on_start(self) -> None:
        await self.ctx.show(TextScreen("Crash task"))
        await self.ctx.status(text="Crash", busy=True)
        self.ctx.spawn(self._boom())

    async def _boom(self) -> None:
        if CrashingTaskApp.gate is not None:
            await CrashingTaskApp.gate.wait()
        raise RuntimeError("boom")


@register
class SlowDownApp(App):
    """on_link_down waits for ``gate`` (a slow speech tail)."""

    id = "slowdown"
    title = "Slow down"
    gate: asyncio.Event | None = None
    downs = 0

    async def on_start(self) -> None:
        await self.ctx.show(TextScreen("Slow down"))

    async def on_link_down(self) -> None:
        SlowDownApp.downs += 1
        if SlowDownApp.gate is not None:
            await SlowDownApp.gate.wait()


@register
class ClosingAskApp(App):
    """Awaits a confirm on its worker while a spawned task closes the app."""

    id = "closingask"
    title = "Closing ask"
    gate: asyncio.Event | None = None

    async def on_start(self) -> None:
        await self.ctx.show(ListScreen("Ask", [Item("q", "Question")], on_select=self._select))
        self.ctx.spawn(self._closer())

    async def _select(self, screen, index, item) -> None:
        await self.ctx.popup("Sure?", ok="Yes", cancel="No")

    async def _closer(self) -> None:
        assert ClosingAskApp.gate is not None
        await ClosingAskApp.gate.wait()
        await self.ctx.close()


@register
class TapApp(App):
    id = "tapapp"
    title = "Tap"
    taps: list[tuple[int, int]] = []
    keys: list[str] = []
    events: list[Event] = []

    async def on_start(self) -> None:
        await self.ctx.show(TextScreen("Tap", keys=["up", "down"], on_tap=self._tap, on_key=self._key))

    def _tap(self, screen, x, y) -> None:
        TapApp.taps.append((x, y))

    def _key(self, screen, key) -> bool:
        TapApp.keys.append(key)
        return True

    async def on_event(self, ev: Event) -> None:
        TapApp.events.append(ev)


# ------------------------------------------------- teardown from app tasks

@pytest.mark.asyncio
async def test_app_task_failure_tears_down_fully_on_a_suspending_link(registry: SessionRegistry):
    CrashingTaskApp.gate = asyncio.Event()
    link = SuspendingLink()
    task = await start_link(registry, link)
    await select(link, "crashtask", rounds=12)
    assert link.last("screen.show")["title"] == "Crash task"
    link.clear()
    CrashingTaskApp.gate.set()
    await settle(30)
    session = next(iter(registry.sessions.values()))
    types = [m["t"] for m in link.sent_json()]
    assert "popup.show" in types and types.index("popup.show") < types.index("screen.show")
    show = link.last("screen.show")
    assert show["title"] == "Apps"                             # the launcher was re-shown
    assert session.top_screen is not None and session.top_screen.sid == show["sid"]
    assert link.last("status.set")["busy"] is False             # the launcher's on_resume ran
    assert [a.id for a in session.apps] == ["launcher"]
    assert session.live_tasks == 0
    await select(link, "echo", rounds=12)                       # the device is not stuck on a dead sid
    assert link.last("screen.show")["title"] == "Echo"
    assert not task.done()
    link.disconnect()
    await settle(10)


@pytest.mark.asyncio
async def test_closing_an_app_hides_its_pending_question(registry: SessionRegistry):
    ClosingAskApp.gate = asyncio.Event()
    link = FakeLink()
    await start_link(registry, link)
    await select(link, "closingask")
    await select(link, "q")
    popup = link.last("popup.show")
    assert popup["kind"] == "confirm"
    link.clear()
    ClosingAskApp.gate.set()
    await settle(12)
    assert link.last("popup.hide") == {"t": "popup.hide", "pid": popup["pid"]}
    assert link.last("screen.show")["title"] == "Apps"
    session = next(iter(registry.sessions.values()))
    assert session.pending_popup is None and session.live_tasks == 0
    link.disconnect()
    await settle(10)


# ------------------------------------------------------- re-show fallback

def _unfittable(screen: TextScreen) -> None:
    def to_show(device):
        return M.ScreenShow(sid=screen.sid, type="text", title="Huge", body="y" * 3000)
    screen.to_show = to_show        # type: ignore[method-assign]


@pytest.mark.asyncio
async def test_reshow_that_does_not_fit_falls_back_to_the_launcher_on_resume(harness: Harness):
    await harness.connect()
    await harness.select_app("echo")
    _unfittable(harness.session.top_screen)
    token = harness.link.last("welcome")["session"]
    await harness.disconnect()
    await harness.connect(session=token)
    assert harness.link.last("welcome")["resumed"] is True
    types = [m["t"] for m in harness.link.sent_json()]
    assert types[:2] == ["welcome", "status.set"] and "screen.show" in types
    assert harness.link.last("screen.show")["title"] == "Apps"
    assert [a.id for a in harness.session.apps] == ["launcher"]
    assert not harness.link.closed and harness.session.connected
    assert harness.task is not None and not harness.task.done()
    await harness.send({"t": "ping", "ts": 1})
    assert harness.link.last("pong") == {"t": "pong", "ts": 1}


@pytest.mark.asyncio
async def test_reshow_that_does_not_fit_falls_back_on_local_screen_resync(harness: Harness):
    await harness.connect()
    await harness.select_app("echo")
    _unfittable(harness.session.top_screen)
    harness.link.clear()
    await harness.send({"t": "ev.local", "screen": "settings"})
    await harness.send({"t": "ev.local", "screen": None})
    assert harness.link.last("screen.show")["title"] == "Apps"
    assert not harness.link.closed and harness.session.connected


# ------------------------------------------------------- link lifecycle

@pytest.mark.asyncio
async def test_reconnect_waits_for_the_apps_link_down_to_finish(harness: Harness):
    SlowDownApp.gate = asyncio.Event()
    SlowDownApp.downs = 0
    await harness.connect()
    await harness.select_app("slowdown")
    token = harness.link.last("welcome")["session"]
    harness.link.disconnect()
    await settle(8)
    assert SlowDownApp.downs == 1 and not harness.session.connected
    await harness.connect(session=token)            # arrives while on_link_down is still running
    assert harness.link.last("welcome") is None       # attach waits for the teardown
    SlowDownApp.gate.set()
    await settle(12)
    assert harness.link.last("welcome")["resumed"] is True
    assert harness.link.last("screen.show")["title"] == "Slow down"
    assert SlowDownApp.downs == 1 and harness.session.connected


@pytest.mark.asyncio
async def test_replacing_a_half_open_link_does_not_wait_for_its_close(registry: SessionRegistry):
    old = BlockingCloseLink()
    old_task = await start_link(registry, old)
    token = old.last("welcome")["session"]
    session = next(iter(registry.sessions.values()))
    new = FakeLink()
    new_task = await start_link(registry, new, session=token)
    assert new.last("welcome")["resumed"] is True        # without the old close ever finishing
    assert new.last("screen.show")["title"] == "Apps"
    assert old.close_calls == 1 and not old.closed
    assert session.link is new and session.connected
    old.gate.set()
    await settle(10)
    assert old.closed and old_task.done()
    assert session.link is new and session.connected and registry.expiring == 0
    new.feed_json({"t": "ping", "ts": 7})
    await settle(4)
    assert new.last("pong") == {"t": "pong", "ts": 7}
    new.disconnect()
    await settle(10)
    assert new_task.done()


# -------------------------------------------------- push-to-talk by stream

@pytest.mark.asyncio
async def test_ptt_stop_with_a_stale_sid_still_closes_the_capture(harness: Harness, clock):
    await harness.connect()
    await harness.select_app("echo")
    sid = harness.sid()
    await harness.send({"t": "ev.ptt", "sid": sid, "state": "start", "stream": 1})
    for n in range(10):
        harness.link.feed_audio(A.pack_audio(A.FMT_PCM16, 1, n, FRAME))
    await settle(6)
    await harness.session._reshow_top()                  # the screen changed under the user's thumb
    assert harness.sid() != sid
    await harness.send({"t": "ev.ptt", "sid": sid, "state": "stop", "stream": 1})
    cap = harness.session.capture
    assert cap is not None and cap.stopped_at is not None
    assert harness.link.last("audio.play") is not None   # the stop reached the echo app
    clock.advance(L.LATE_FRAME_GRACE_MS + 1)
    harness.link.feed_audio(A.pack_audio(A.FMT_PCM16, 1, 10, FRAME))
    await settle(4)
    assert harness.session.stats["dropped_audio"] == 1 and harness.session.capture is None


@pytest.mark.asyncio
async def test_ptt_capture_stops_keeping_frames_past_its_cap(harness: Harness):
    await harness.connect()
    await harness.select_app("echo")
    sid = harness.sid()
    await harness.send({"t": "ev.ptt", "sid": sid, "state": "start", "stream": 1})
    cap = harness.session.capture
    assert cap is not None and cap.max_bytes == L.MAX_PTT_CAPTURE_S * L.SAMPLE_RATE * L.BYTES_PER_SAMPLE
    cap.max_bytes = 10 * len(FRAME)
    for n in range(14):
        harness.link.feed_audio(A.pack_audio(A.FMT_PCM16, 1, n, FRAME))
    await settle(8)
    assert harness.session.stats["dropped_audio"] == 4 and cap.overflowed
    assert harness.session.capture is cap                # the stop and the grace window still work
    await harness.send({"t": "ev.ptt", "sid": sid, "state": "stop", "stream": 1})
    assert "Recorded 0.2 s" in "".join(m["text"] for m in harness.link.of_type("text.append"))
    assert harness.link.last("audio.play") is not None


@pytest.mark.asyncio
async def test_mic_stop_ignores_a_device_capture_and_frames_after_the_grace_are_dropped(harness: Harness, clock):
    await harness.connect()
    await harness.select_app("echo")
    sid = harness.sid()
    await harness.send({"t": "ev.ptt", "sid": sid, "state": "start", "stream": 1})
    await harness.session.mic_stop()
    assert harness.link.last("mic.stop") is None and harness.session.capture.stopped_at is None
    await harness.send({"t": "ev.ptt", "sid": sid, "state": "stop", "stream": 1})
    assert harness.session.capture is not None
    clock.advance(L.LATE_FRAME_GRACE_MS + 1)
    harness.link.feed_audio(A.pack_audio(A.FMT_PCM16, 1, 0, FRAME))
    await settle(4)
    assert harness.session.stats["dropped_audio"] == 1 and harness.session.capture is None


# --------------------------------------------------------------- time

@pytest.mark.asyncio
async def test_time_is_resent_daily_and_on_tz_change(harness: Harness, clock, monkeypatch):
    await harness.connect()
    welcome_tz = harness.link.last("welcome")["tz_offset_min"]
    harness.link.clear()
    clock.advance(10_000)
    harness.session.last_rx = clock.monotonic()
    await settle(6)
    assert harness.link.last("time") is None                 # unchanged offset, not yet a day: nothing
    clock.advance(L.TIME_RESEND_S * 1000)
    harness.session.last_rx = clock.monotonic()              # the device kept pinging
    await settle(6)
    sent = harness.link.last("time")
    assert sent is not None and isinstance(sent["time"], int) and sent["tz_offset_min"] == welcome_tz
    harness.link.clear()
    monkeypatch.setattr(Session, "_tz_offset_min", staticmethod(lambda: welcome_tz + 60))
    clock.advance(10_000)
    harness.session.last_rx = clock.monotonic()
    await settle(6)
    assert harness.link.last("time")["tz_offset_min"] == welcome_tz + 60
    harness.link.clear()
    clock.advance(10_000)
    harness.session.last_rx = clock.monotonic()
    await settle(6)
    assert harness.link.last("time") is None                 # a change is sent once


# ---------------------------------------------------------- hello checks

@pytest.mark.asyncio
async def test_hello_over_the_size_cap_is_refused(registry: SessionRegistry):
    link = FakeLink()
    task = await start_link(registry, link, caps={**DEFAULT_CAPS, "pad": "x" * 3000})
    assert link.last("error")["code"] == "too_big"
    assert link.closed and task.done() and registry.sessions == {}


@pytest.mark.asyncio
async def test_tiny_max_msg_is_refused_before_a_session_exists(registry: SessionRegistry):
    link = FakeLink()
    task = await start_link(registry, link, caps={**DEFAULT_CAPS, "max_msg": 100})
    assert link.last("error")["code"] == "bad_field" and link.last("welcome") is None
    assert link.closed and task.done() and registry.sessions == {}


@pytest.mark.asyncio
async def test_hello_dev_and_fw_are_validated(registry: SessionRegistry):
    for bad in (dict(dev="x\nforged line"), dict(dev="d" * 65), dict(fw="0.1\x1b[31m"), dict(dev="")):
        link = FakeLink()
        task = await start_link(registry, link, **bad)
        assert link.last("error")["code"] == "bad_field" and task.done() and link.closed
    assert registry.sessions == {}
    link = FakeLink()
    await start_link(registry, link, dev="esp32s3-a1b2c3", fw="0.1.0+g1a2b3c")
    assert link.last("welcome") is not None
    link.disconnect()
    await settle(8)


def test_hello_validation_at_the_message_layer():
    for raw in (b'{"t":"hello","proto":1,"dev":"a\\nb","fw":"x"}', b'{"t":"hello","proto":1,"dev":"' + b"d" * 65 + b'","fw":"x"}',
                b'{"t":"hello","proto":1,"dev":"ok","fw":"\\u001b"}'):
        with pytest.raises(M.ProtocolError) as exc:
            M.decode(raw)
        assert exc.value.code == "bad_field"
    assert isinstance(M.decode(b'{"t":"hello","proto":1,"dev":"sim-0001","fw":"sim-0.1"}'), M.Hello)


@pytest.mark.asyncio
async def test_deeply_nested_json_is_bad_json_not_a_crash(harness: Harness):
    await harness.connect()
    harness.link.clear()
    harness.link.feed_text("[" * 1500)
    await settle(6)
    assert harness.link.last("error")["code"] == "bad_json"
    await harness.send({"t": "ping", "ts": 1})
    assert harness.link.last("pong") is not None            # the link is still up
    with pytest.raises(M.ProtocolError) as exc:
        M.decode(b"[" * 1500)
    assert exc.value.code == "bad_json"


@pytest.mark.asyncio
async def test_auth_compare_is_constant_time_and_handles_non_ascii(registry: SessionRegistry, settings):
    settings.auth_token = "secret"
    link = FakeLink()
    task = await start_link(registry, link, auth="café")
    assert link.last("bye")["reason"] == "auth" and task.done()
    settings.auth_token = "secrét"
    ok = FakeLink()
    await start_link(registry, ok, auth="secrét")
    assert ok.last("welcome") is not None
    ok.disconnect()
    await settle(8)


# -------------------------------------------------------------- registry

@pytest.mark.asyncio
async def test_registry_bounds_the_sessions_it_keeps(services):
    registry = SessionRegistry(services, brain_name="t", keep_s=600, max_sessions=2)
    for dev in ("dev-a", "dev-b"):
        link = FakeLink()
        await start_link(registry, link, dev=dev)
        link.disconnect()
        await settle(8)
    assert set(registry.sessions) == {"dev-a", "dev-b"} and registry.expiring == 2
    evicted = registry.sessions["dev-a"]
    link = FakeLink()
    await start_link(registry, link, dev="dev-c")
    assert set(registry.sessions) == {"dev-b", "dev-c"}     # the oldest idle session made room
    assert registry.expiring == 1 and evicted.live_tasks == 0 and evicted.apps == []
    assert link.last("welcome") is not None
    link.disconnect()
    await settle(8)
    await registry.shutdown()


@pytest.mark.asyncio
async def test_registry_refuses_with_busy_when_every_session_is_live(services):
    registry = SessionRegistry(services, brain_name="t", keep_s=600, max_sessions=2)
    links = []
    for dev in ("dev-a", "dev-b"):
        link = FakeLink()
        await start_link(registry, link, dev=dev)
        links.append(link)
    newcomer = FakeLink()
    task = await start_link(registry, newcomer, dev="dev-c")
    assert newcomer.last("bye") == {"t": "bye", "reason": "busy"} and newcomer.closed and task.done()
    assert set(registry.sessions) == {"dev-a", "dev-b"}
    for link in links:
        link.disconnect()
    await settle(8)
    await registry.shutdown()


@pytest.mark.asyncio
async def test_tokenless_hello_for_a_live_link_is_refused_with_busy(harness: Harness):
    await harness.connect()
    await harness.select_app("echo")
    device_link = harness.link
    session = harness.session
    token = session.token
    stranger = FakeLink()
    task = asyncio.create_task(harness.registry.handle(stranger))
    await settle()
    stranger.feed_json(hello_dict("dev-1"))                 # same dev id, no session token
    await settle(8)
    probe = device_link.last("ping")
    assert probe is not None                                 # the real device is asked whether it is alive
    device_link.feed_json({"t": "pong", "ts": probe.get("ts")})
    await settle(8)
    assert stranger.last("bye") == {"t": "bye", "reason": "busy"} and stranger.closed and task.done()
    assert not device_link.closed and session.link is device_link and session.connected
    assert session.token == token and [a.id for a in session.apps] == ["launcher", "echo"]


@pytest.mark.asyncio
async def test_tokenless_hello_replaces_a_silent_link_after_the_probe(harness: Harness, clock):
    await harness.connect()
    await harness.select_app("echo")
    old_link = harness.link
    session = harness.session
    rebooted = FakeLink()
    task = asyncio.create_task(harness.registry.handle(rebooted))
    await settle()
    rebooted.feed_json(hello_dict("dev-1"))
    await settle(8)
    assert rebooted.last("welcome") is None                 # waiting for the probe
    clock.advance(int(L.REPLACE_PROBE_S * 1000) + 100)
    await settle(12)
    welcome = rebooted.last("welcome")
    assert welcome is not None and welcome["resumed"] is False
    assert rebooted.last("screen.show")["title"] == "Apps"
    assert session.link is rebooted and old_link.closed
    harness.link, harness.task = rebooted, task


@pytest.mark.asyncio
async def test_tokenless_hello_replaces_a_dead_link_at_once(harness: Harness):
    await harness.connect()
    old_link = harness.link
    old_link.closed = True                                    # the peer is gone, the brain has not noticed
    rebooted = FakeLink()
    task = asyncio.create_task(harness.registry.handle(rebooted))
    await settle()
    rebooted.feed_json(hello_dict("dev-1"))
    await settle(10)
    assert rebooted.last("welcome") is not None and harness.session.link is rebooted
    harness.link, harness.task = rebooted, task


# ---------------------------------------------------------- BLE profile

@pytest.mark.asyncio
async def test_audio_profile_of_the_link_drives_the_negotiation(registry: SessionRegistry):
    caps = {**DEFAULT_CAPS, "mic": ["pcm16", "adpcm"], "spk": ["pcm16", "adpcm"]}
    ble = BleLikeLink()
    await start_link(registry, ble, dev="ble-1", caps=caps)
    play_buf = caps["play_buf_ms"]
    assert ble.last("welcome")["audio"] == {"mic": "adpcm", "spk": "adpcm", "rate": 16000, "chunk_ms": L.BLE_CHUNK_MS,
                                            "preroll_ms": L.BLE_PREROLL_MS,
                                            "ahead_ms": L.ahead_ms_for(play_buf, cap=L.BLE_AHEAD_MS, margin=L.BLE_AHEAD_MARGIN_MS)}
    ws = FakeLink()
    await start_link(registry, ws, dev="ws-1", caps=caps)
    assert ws.last("welcome")["audio"] == {"mic": "pcm16", "spk": "pcm16", "rate": 16000, "chunk_ms": 40,
                                           "preroll_ms": 200, "ahead_ms": L.ahead_ms_for(play_buf)}
    for link in (ble, ws):
        link.disconnect()
    await settle(8)


# ------------------------------------------------- previously untested paths

@pytest.mark.asyncio
async def test_tap_forced_keys_and_fallback_events_are_routed(harness: Harness):
    TapApp.taps.clear()
    TapApp.keys.clear()
    TapApp.events.clear()
    await harness.connect()
    await harness.select_app("tapapp")
    sid = harness.sid()
    assert harness.link.last("screen.show")["keys"] == ["up", "down"]
    await harness.send({"t": "ev.tap", "sid": sid, "x": 12, "y": 34})
    assert TapApp.taps == [(12, 34)]
    await harness.key("up")
    assert TapApp.keys == ["up"]
    await harness.send({"t": "ev.tap", "sid": sid + 100, "x": 1, "y": 1})
    assert harness.session.stats["stale_events"] == 1
    await harness.key("back")
    launcher_sid = harness.sid()
    await harness.send({"t": "ev.tap", "sid": launcher_sid, "x": 5, "y": 5})   # no on_tap: nothing breaks
    assert harness.link.of_type("error") == [] and not harness.link.closed


@pytest.mark.asyncio
async def test_device_error_messages_are_logged_not_answered(harness: Harness):
    await harness.connect()
    harness.link.clear()
    errors_before = harness.session.stats["errors_rx"]
    await harness.send({"t": "error", "code": "bad_field", "msg": "x"})
    await harness.send({"t": "ping", "ts": 2})
    assert harness.link.of_type("error") == [] and harness.link.last("pong") == {"t": "pong", "ts": 2}
    assert not harness.link.closed and harness.session.stats["errors_rx"] == errors_before


@pytest.mark.asyncio
async def test_ids_wrap_inside_their_ranges(harness: Harness):
    await harness.connect()
    s = harness.session
    ids = [s.next_stream() for _ in range(130)]
    assert ids[0] == 128 and ids[127] == 255 and ids[128] == 128
    assert all(L.BRAIN_STREAM_MIN <= i <= L.BRAIN_STREAM_MAX for i in ids)
    s._sid = 65534
    assert [s.next_sid() for _ in range(3)] == [65535, 1, 2]
    s._pid = 65534
    assert [s.next_pid() for _ in range(3)] == [65535, 1, 2]

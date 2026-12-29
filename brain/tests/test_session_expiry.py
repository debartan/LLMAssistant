"""Session keep time, reconnect races and the task registry: nothing may
outlive the connection or the app that owns it."""

import asyncio

import pytest

from pocket_brain.clock import settle
from tests.conftest import Harness

KEEP_MS = 600_000


@pytest.mark.asyncio
async def test_expiry_removes_the_session_and_stops_its_apps(harness: Harness, clock):
    await harness.connect()
    await harness.select_app("pomodoro")
    await harness.select(0, "preset0")                # a running timer: a spawned ticker task
    session = harness.session
    assert session.live_tasks >= 1
    workers = [w.task for w in session._workers.values()]
    await harness.disconnect()
    assert harness.registry.expiring == 1
    clock.advance(KEEP_MS + 1)
    await settle(10)
    assert "dev-1" not in harness.registry.sessions
    assert harness.registry.expiring == 0
    assert session.apps == [] and session.screens == []
    assert session.live_tasks == 0 and session._tasks == {}
    assert all(t.done() for t in workers)


@pytest.mark.asyncio
async def test_reconnect_cancels_the_expiry(harness: Harness, clock):
    await harness.connect()
    token = harness.link.last("welcome")["session"]
    await harness.disconnect()
    assert harness.registry.expiring == 1
    await harness.connect(session=token)
    assert harness.registry.expiring == 0
    for n in range(KEEP_MS // 9000 + 2):               # a live device pings within the keepalive
        clock.advance(9000)
        await settle(4)
        harness.link.feed_json({"t": "ping", "ts": n})
        await settle(4)
    assert "dev-1" in harness.registry.sessions and harness.session.connected
    assert harness.registry.expiring == 0


@pytest.mark.asyncio
async def test_expiry_uses_the_clock_not_wall_time(harness: Harness, clock):
    await harness.connect()
    await harness.disconnect()
    clock.advance(KEEP_MS - 1000)
    await settle(10)
    assert "dev-1" in harness.registry.sessions        # 1 s of keep time left
    clock.advance(2000)
    await settle(10)
    assert "dev-1" not in harness.registry.sessions


@pytest.mark.asyncio
async def test_reconnect_before_the_old_link_closes_keeps_the_new_link(harness: Harness):
    """A device that comes back before the brain noticed the drop (storm,
    late BLE timeout): the stale link's detach must not tear down the new
    connection."""
    await harness.connect()
    await harness.select_app("echo")
    token = harness.link.last("welcome")["session"]
    old_link, old_task = harness.link, harness.task
    await harness.connect(session=token)               # second link, old one still open
    new_link = harness.link
    session = harness.session
    assert old_link.closed, "the brain closes the replaced link"
    assert session.connected and session.link is not None
    assert new_link.last("welcome")["resumed"] is True
    assert new_link.last("screen.show")["title"] == "Echo"
    await settle(10)                                   # the old pump finishes and detaches (stale)
    assert old_task is not None and old_task.done()
    assert session.connected, "the stale detach must be ignored"
    assert harness.registry.expiring == 0
    sid = harness.sid()
    new_link.clear()
    await harness.send({"t": "ev.key", "sid": sid, "key": "back"})   # the new link still works
    assert new_link.last("screen.show")["title"] == "Apps"


@pytest.mark.asyncio
async def test_replaced_link_gives_apps_a_link_down_and_the_session_still_expires(harness: Harness, clock):
    await harness.connect()
    await harness.select_app("pomodoro")
    await harness.select(0, "preset0")
    session = harness.session
    app = session.apps[-1]
    downs: list[int] = []
    original = app.on_link_down

    async def counting() -> None:
        downs.append(1)
        await original()

    app.on_link_down = counting                        # type: ignore[method-assign]
    token = harness.link.last("welcome")["session"]
    await harness.connect(session=token)               # replace while the old link is still open
    await settle(10)
    assert downs == [1], "apps see the old link go down exactly once"
    assert session.connected and harness.registry.expiring == 0
    assert harness.link.last("screen.show")["type"] == "meter"   # the timer screen resumed
    await harness.disconnect()                         # now a real drop
    assert harness.registry.expiring == 1
    clock.advance(KEEP_MS + 1)
    await settle(10)
    assert "dev-1" not in harness.registry.sessions
    assert harness.registry.expiring == 0 and session.live_tasks == 0


@pytest.mark.asyncio
async def test_keepalive_watchdog_follows_the_link(harness: Harness, clock):
    """The watchdog of a replaced link must neither close the new link nor
    linger as a task."""
    await harness.connect()
    token = harness.link.last("welcome")["session"]
    first_watchdog = harness.session._keepalive_task
    await harness.connect(session=token)
    await settle(6)
    assert first_watchdog is not None and first_watchdog.done()
    assert harness.session._keepalive_task is not first_watchdog
    clock.advance(15_000)                              # well inside the keepalive window
    await settle(6)
    assert not harness.link.closed
    harness.link.feed_json({"t": "ping", "ts": 1})
    await settle(4)
    assert harness.link.last("pong") == {"t": "pong", "ts": 1}


@pytest.mark.asyncio
async def test_task_registry_does_not_grow_with_app_churn(harness: Harness):
    await harness.connect()
    session = harness.session
    for _ in range(5):
        await harness.select_app("pomodoro")
        await harness.select(0, "preset0")
        assert session.live_tasks >= 1
        await harness.key("back")                       # "Leave the running timer?"
        pid = harness.link.last("popup.show")["pid"]
        await harness.send({"t": "ev.popup", "pid": pid, "result": "ok"})
        await harness.key("back")                       # presets -> launcher
        assert harness.link.last("screen.show")["title"] == "Apps"
    await settle(6)
    assert session._tasks == {}
    assert session.live_tasks == 0
    assert len(session._workers) == 1                  # the launcher only
    assert [a.id for a in session.apps] == ["launcher"]
    live = [t for t in asyncio.all_tasks() if not t.done()]
    assert len(live) <= 4                              # registry handle, worker, watchdog, this test


def test_keep_time_comes_from_the_environment(monkeypatch):
    from pocket_brain.config import Settings

    monkeypatch.setenv("SESSION_KEEP_S", "42")
    assert Settings().session_keep_s == 42.0
    monkeypatch.delenv("SESSION_KEEP_S")
    assert Settings().session_keep_s == 600.0

"""Regression tests for the Pomodoro ticker: one ticker per timer, however
quickly the user resets and restarts."""

import pytest

from tests.conftest import Harness
from tests.test_apps_pomodoro import start, tick


@pytest.mark.asyncio
async def test_reset_then_immediate_restart_runs_one_ticker(harness: Harness):
    await start(harness)
    await tick(harness, 2)
    assert harness.link.last("meter.set")["text"] == "24:58"
    await harness.key("long")
    popup = harness.link.last("popup.show")
    await harness.send({"t": "ev.popup", "pid": popup["pid"], "result": "ok"})
    assert harness.link.last("screen.show")["type"] == "list"
    await harness.select_app("preset0")                     # within the same virtual second
    assert harness.session.live_tasks == 1
    harness.link.clear()
    await tick(harness, 1)
    updates = harness.link.of_type("meter.set")
    assert [u["text"] for u in updates] == ["24:59"]         # one tick per second, not two
    await tick(harness, 1)
    assert harness.link.last("meter.set")["text"] == "24:58"


@pytest.mark.asyncio
async def test_pause_then_back_then_restart_runs_one_ticker(harness: Harness):
    await start(harness)
    await tick(harness, 1)
    await harness.key("select")                             # pause
    await harness.key("back")                               # leaves without a question when paused
    assert harness.link.last("screen.show")["type"] == "list"
    await harness.select_app("preset1")
    assert harness.session.live_tasks == 1
    harness.link.clear()
    await tick(harness, 1)
    assert [u["text"] for u in harness.link.of_type("meter.set")] == ["49:59"]

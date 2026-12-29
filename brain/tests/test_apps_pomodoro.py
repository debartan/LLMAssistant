import pytest

from pocket_brain.apps import pomodoro
from pocket_brain.clock import settle
from tests.conftest import Harness


async def tick(h: Harness, seconds: int) -> None:
    """Advance virtual time one second at a time; the device pings every
    10 s like the real one does, so the keepalive watchdog stays quiet."""
    for i in range(seconds):
        h.clock.advance(1000)
        await settle(4)
        if i % 10 == 9:
            await h.send({"t": "ping", "ts": h.clock.now_ms()})


async def start(h: Harness, preset: str = "preset0") -> int:
    await h.connect()
    await h.select_app("pomodoro")
    await h.select_app(preset)
    return h.sid()


@pytest.mark.asyncio
async def test_presets_list_then_meter_counts_down(harness: Harness):
    await harness.connect()
    await harness.select_app("pomodoro")
    show = harness.link.last("screen.show")
    assert show["type"] == "list" and [it["label"] for it in show["items"]][:2] == ["25 + 5", "50 + 10"]
    await harness.select_app("preset0")
    show = harness.link.last("screen.show")
    assert show["type"] == "meter" and show["mode"] == "progress"
    assert show["label"] == "Focus" and show["value"] == 100 and show["text"] == "25:00"
    assert harness.link.last("status.set")["busy"] is True
    await tick(harness, 1)
    upd = harness.link.last("meter.set")
    assert upd["text"] == "24:59" and upd["value"] == 99


@pytest.mark.asyncio
async def test_select_pauses_and_resumes(harness: Harness):
    await start(harness)
    await tick(harness, 2)
    await harness.key("select")
    assert harness.link.last("meter.set")["label"] == "Focus (paused)"
    sent = len(harness.link.of_type("meter.set"))
    await tick(harness, 5)
    assert len(harness.link.of_type("meter.set")) == sent      # frozen while paused
    await harness.key("select")
    assert harness.link.last("meter.set")["label"] == "Focus"
    await tick(harness, 1)
    assert harness.link.last("meter.set")["text"] == "24:57"


@pytest.mark.asyncio
async def test_long_press_confirms_reset(harness: Harness):
    await start(harness)
    await harness.key("long")
    popup = harness.link.last("popup.show")
    assert popup["kind"] == "confirm" and popup["text"] == "Reset the timer?"
    await harness.send({"t": "ev.popup", "pid": popup["pid"], "result": "cancel"})
    assert harness.link.last("screen.show")["type"] == "meter"
    await harness.key("long")
    popup = harness.link.last("popup.show")
    await harness.send({"t": "ev.popup", "pid": popup["pid"], "result": "ok"})
    assert harness.link.last("screen.show")["type"] == "list"
    assert harness.link.last("status.set")["busy"] is False


@pytest.mark.asyncio
async def test_back_asks_while_running_and_leaves_when_paused(harness: Harness):
    await start(harness)
    await harness.key("back")
    popup = harness.link.last("popup.show")
    assert popup["text"] == "Leave the running timer?"
    await harness.send({"t": "ev.popup", "pid": popup["pid"], "result": "cancel"})
    assert harness.link.last("screen.show")["type"] == "meter"
    await harness.key("select")                             # pause
    popups = len(harness.link.of_type("popup.show"))
    await harness.key("back")                               # no question when paused
    assert len(harness.link.of_type("popup.show")) == popups
    assert harness.link.last("screen.show")["type"] == "list"


@pytest.mark.asyncio
async def test_phase_end_toasts_speaks_and_starts_the_break(harness: Harness, monkeypatch):
    monkeypatch.setattr(pomodoro, "PRESETS", [("1 + 1", 1, 1)])
    await start(harness)
    await tick(harness, 60)
    toasts = [p["text"] for p in harness.link.of_type("popup.show") if p["kind"] == "toast"]
    assert toasts == ["Time's up"]
    assert harness.session.speaker.spoken[-1].startswith("Time's up")
    upd = harness.link.last("meter.set")
    assert upd["label"] == "Break" and upd["text"] == "01:00" and upd["value"] == 100
    await tick(harness, 60)
    toasts = [p["text"] for p in harness.link.of_type("popup.show") if p["kind"] == "toast"]
    assert toasts[-1] == "Break over"
    assert harness.link.last("meter.set")["label"] == "Focus"
    # the ticker is still alive and the app leaves cleanly from the launcher's point of view
    await harness.key("select")
    await harness.key("back")
    assert harness.link.last("screen.show")["type"] == "list"
    await harness.key("back")
    assert harness.link.last("screen.show")["title"] == "Apps"

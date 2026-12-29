import asyncio

import pytest

from pocket_brain.apps.base import App, register
from pocket_brain.clock import settle
from pocket_brain.screens import ListScreen, Item, TextScreen
from tests.conftest import Harness


@register
class BrokenApp(App):
    id = "broken"
    title = "Broken"

    async def on_start(self) -> None:
        await self.ctx.show(TextScreen("Broken", on_key=self._key))

    async def _key(self, screen, key):
        raise RuntimeError("boom")


@register
class AskApp(App):
    id = "ask"
    title = "Ask"
    answers: list[str] = []

    async def on_start(self) -> None:
        await self.ctx.show(ListScreen("Ask", [Item("q", "Question")], on_select=self._select))

    async def _select(self, screen, index, item):
        result = await self.ctx.popup("Sure?", ok="Yes", cancel="No")
        AskApp.answers.append(result)


@pytest.mark.asyncio
async def test_select_opens_app_and_back_returns(harness: Harness):
    await harness.connect()
    launcher_sid = harness.sid()
    await harness.select_app("echo")
    show = harness.link.last("screen.show")
    assert show["type"] == "text" and show["title"] == "Echo" and show["ptt"] == "hold"
    assert show["sid"] != launcher_sid
    assert harness.link.last("status.set")["text"] == "Echo"
    assert [a.id for a in harness.session.apps] == ["launcher", "echo"]
    await harness.key("back")
    show = harness.link.last("screen.show")
    assert show["type"] == "list" and show["title"] == "Apps" and show["sid"] not in (launcher_sid, )
    assert [a.id for a in harness.session.apps] == ["launcher"]


@pytest.mark.asyncio
async def test_stale_sid_events_are_dropped(harness: Harness):
    await harness.connect()
    sid = harness.sid()
    await harness.send({"t": "ev.select", "sid": sid + 100, "idx": 0, "id": "echo"})
    assert [a.id for a in harness.session.apps] == ["launcher"]
    assert harness.session.stats["stale_events"] == 1


@pytest.mark.asyncio
async def test_popup_future_resolves_from_device(harness: Harness):
    AskApp.answers.clear()
    await harness.connect()
    idx = [it["id"] for it in harness.link.last("screen.show")["items"]].index("ask")
    await harness.select(idx, "ask")
    await harness.select(0, "q")
    popup = harness.link.last("popup.show")
    assert popup["kind"] == "confirm" and popup["ok"] == "Yes"
    await harness.send({"t": "ev.popup", "pid": popup["pid"] + 5, "result": "ok"})   # stale pid
    assert AskApp.answers == []
    await harness.send({"t": "ev.popup", "pid": popup["pid"], "result": "cancel"})
    assert AskApp.answers == ["cancel"]
    assert harness.session.pending_popup is None


@pytest.mark.asyncio
async def test_app_exception_shows_toast_and_returns_to_launcher(harness: Harness):
    await harness.connect()
    idx = [it["id"] for it in harness.link.last("screen.show")["items"]].index("broken")
    await harness.select(idx, "broken")
    assert harness.link.last("screen.show")["title"] == "Broken"
    await harness.key("up")
    toast = harness.link.last("popup.show")
    assert toast["kind"] == "toast" and "wrong" in toast["text"]
    assert harness.link.last("screen.show")["title"] == "Apps"
    assert [a.id for a in harness.session.apps] == ["launcher"]
    assert not harness.link.closed


@pytest.mark.asyncio
async def test_settings_and_battery_are_mirrored(harness: Harness):
    await harness.connect()
    await harness.send({"t": "ev.settings", "brightness": 30, "input_mode": "touch"})
    assert harness.session.device.settings["brightness"] == 30
    assert harness.session.device.input_mode == "touch"
    await harness.send({"t": "ev.battery", "pct": 55, "charging": True, "usb": True})
    assert harness.session.device.battery == {"pct": 55, "charging": True, "usb": True}
    await harness.send({"t": "ev.local", "screen": "settings"})
    assert harness.session.device.local_screen == "settings"


@pytest.mark.asyncio
async def test_settings_app_cycles_values_through_settings_set(harness: Harness):
    await harness.connect()
    await harness.select_app("settings")
    show = harness.link.last("screen.show")
    assert show["title"] == "Settings" and show["items"][0]["value"] == "80%"
    await harness.select(0, "brightness")
    assert harness.link.last("settings.set") == {"t": "settings.set", "brightness": 100}
    await harness.send({"t": "ev.settings", "brightness": 100})
    assert harness.link.last("list.items")["items"][0]["value"] == "100%"
    await harness.select(2, "input_mode")
    assert harness.link.last("settings.set")["input_mode"] == "buttons"


@pytest.mark.asyncio
async def test_launcher_swallows_back(harness: Harness):
    await harness.connect()
    before = len(harness.link.of_type("screen.show"))
    await harness.key("back")
    assert len(harness.link.of_type("screen.show")) == before

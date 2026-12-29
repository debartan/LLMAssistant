import asyncio

import pytest

from pocket_brain.device import DeviceInfo
from pocket_brain.protocol import limits as L
from pocket_brain.protocol import messages as M
from pocket_brain.screens import (MORE_ID, PREV_ID, Item, ListScreen, MeterScreen, RecordingScreen,
                                  StatusBar, TextScreen)
from pocket_sim.device_model import DEFAULT_CAPS


class Host:
    """Minimal ScreenHost: records what screens send."""

    def __init__(self, caps=None):
        self.device = DeviceInfo(dev="d", caps={**DEFAULT_CAPS, **(caps or {})})
        self.sent: list[M.Message] = []
        self.top = None

    async def send(self, msg):
        msg.validate()
        M.encode_dict(msg.to_dict(), max_bytes=self.device.max_msg)
        self.sent.append(msg)

    def is_top(self, screen):
        return self.top is screen

    def bind(self, screen, sid=1):
        screen.bind(self, sid, app=None)
        self.top = screen


def test_list_pages_to_device_and_message_limits():
    host = Host(caps={"list_max": 32})
    items = [Item(id=f"i{n}", label=f"Item {n}") for n in range(40)]
    screen = ListScreen("Big", items)
    host.bind(screen)
    show = screen.to_show(host.device)
    assert len(show.items) == L.MAX_LIST_ITEMS_PER_MESSAGE
    assert show.items[-1].id == MORE_ID
    assert show.items[0].id == "i0"
    assert show.sel == 0


@pytest.mark.asyncio
async def test_list_more_and_previous_turn_pages_without_the_app():
    host = Host()
    chosen = []
    items = [Item(id=f"i{n}", label=f"Item {n}") for n in range(40)]
    screen = ListScreen("Big", items, on_select=lambda s, i, it: chosen.append((i, it.id)))
    host.bind(screen)
    page0 = screen.to_show(host.device)
    consumed = await screen.handle_select(len(page0.items) - 1, MORE_ID)
    assert consumed and chosen == []
    page1 = host.sent[-1]
    assert isinstance(page1, M.ListItems)
    assert page1.items[0].id == PREV_ID
    assert page1.items[1].id == "i15"
    # selecting row 1 on page 1 is absolute index 15
    await screen.handle_select(1, "i15")
    assert chosen == [(15, "i15")]
    assert screen.sel == 15
    await screen.handle_select(0, PREV_ID)
    assert isinstance(host.sent[-1], M.ListItems) and host.sent[-1].items[0].id == "i0"


@pytest.mark.asyncio
async def test_list_updates_only_when_on_top():
    host = Host()
    screen = ListScreen("A", [Item("a", "A"), Item("b", "B")])
    await screen.set_item(0, label="changed")      # unbound: silent
    assert host.sent == []
    host.bind(screen)
    await screen.set_item(1, value="v")
    assert isinstance(host.sent[-1], M.ListItem) and host.sent[-1].idx == 1 and host.sent[-1].value == "v"
    await screen.set_sel(1)
    assert isinstance(host.sent[-1], M.ListSel) and host.sent[-1].idx == 1
    other = ListScreen("B", [])
    host.top = other
    await screen.set_items([Item("c", "C")])
    assert not isinstance(host.sent[-1], M.ListItems)   # not on top: silent
    assert screen.items[0].id == "c"


@pytest.mark.asyncio
async def test_text_append_chunks_and_ascii_fallback():
    host = Host()
    screen = TextScreen("Chat", footer="Hold to talk", ptt="hold")
    host.bind(screen)
    await screen.append("x" * 500)
    appends = [m for m in host.sent if isinstance(m, M.TextAppend)]
    assert len(appends) == 3 and all(len(m.text) <= L.MAX_TEXT_APPEND for m in appends)
    assert "".join(m.text for m in appends) == "x" * 500
    await screen.append("café — “quoted”…")
    assert host.sent[-1].text == 'cafe - "quoted"...'
    assert screen.body.endswith("…")            # the model keeps the original


@pytest.mark.asyncio
async def test_text_set_body_splits_large_bodies():
    host = Host(caps={"max_msg": 1024})
    screen = TextScreen("Note")
    host.bind(screen)
    await screen.set_body("word " * 600)
    kinds = [type(m).__name__ for m in host.sent]
    assert kinds[0] == "TextBody" and "TextAppend" in kinds
    total = host.sent[0].body + "".join(m.text for m in host.sent[1:])
    assert total == "word " * 600


def test_text_show_leaves_big_body_to_after_show():
    host = Host()
    screen = TextScreen("Note", body="y" * 3000)
    host.bind(screen)
    show = screen.to_show(host.device)
    assert show.body == ""
    asyncio.run(screen.after_show(host.device))
    assert sum(len(m.text) for m in host.sent) == 3000


@pytest.mark.asyncio
async def test_text_trims_to_text_cap():
    host = Host(caps={"text_cap": 100})
    screen = TextScreen("T")
    host.bind(screen)
    await screen.append("a" * 60 + "\n" + "b" * 60)
    assert len(screen.body) <= 100 and screen.body.startswith("b")


@pytest.mark.asyncio
async def test_recording_keeps_full_transcript_sends_tail():
    host = Host(caps={"rec_lines": 3})
    screen = RecordingScreen("Rec", hint="press to stop")
    host.bind(screen)
    for n in range(5):
        await screen.add_line(f"line {n}")
    assert len(screen.lines) == 5
    assert screen.to_show(host.device).lines == ["line 2", "line 3", "line 4"]
    await screen.add_line("line 4 fixed", replace=True)
    assert isinstance(host.sent[-1], M.RecLine) and host.sent[-1].replace
    await screen.set_state("processing", hint="Finishing")
    assert isinstance(host.sent[-1], M.RecState) and host.sent[-1].state == "processing"


@pytest.mark.asyncio
async def test_meter_clamps_and_patches():
    host = Host()
    screen = MeterScreen("Pomodoro", label="Focus", value=250)
    host.bind(screen)
    assert screen.to_show(host.device).value == 100
    await screen.set(value=-5, text="00:10")
    assert host.sent[-1].value == 0 and host.sent[-1].text == "00:10"


def test_status_bar_diff_sends_only_changes():
    bar = StatusBar()
    assert bar.diff(None, None) is None
    msg = bar.diff("Chat", None)
    assert msg is not None and msg.text == "Chat" and msg.busy is None
    assert bar.diff("Chat", False) is None
    msg = bar.diff(None, True)
    assert msg is not None and msg.busy is True


def test_long_strings_are_clipped_on_encode():
    host = Host()
    screen = ListScreen("A title that is far longer than the device allows", [Item("a", "L" * 100, "V" * 50)])
    host.bind(screen)
    d = screen.to_show(host.device).to_dict()
    assert len(d["title"]) == L.MAX_TITLE and d["title"].endswith("...")
    assert len(d["items"][0]["label"]) == L.MAX_LABEL
    assert len(d["items"][0]["value"]) == L.MAX_VALUE

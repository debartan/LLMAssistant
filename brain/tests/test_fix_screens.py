"""Regression tests for the review findings on screens and text chunking:
lossless chunking, list paging that shows every item once and fits the
device's max_msg, text bodies sized by their JSON-escaped length, and
recording tails that are clipped and fit."""

import asyncio

import pytest

from pocket_brain.protocol import limits as L
from pocket_brain.protocol import messages as M
from pocket_brain.screens import MORE_ID, PREV_ID, Item, ListScreen, RecordingScreen, TextScreen, wire_len
from pocket_brain.util.text import chunk_json_text, chunk_text, json_len
from tests.test_screens import Host


# ------------------------------------------------------------------ text

def test_chunk_text_never_exceeds_limit_and_is_lossless():
    text = "a" * 240 + " " + "b" * 10                 # a space exactly at index 240 used to give a 241-char piece
    pieces = chunk_text(text, 240)
    assert [len(p) for p in pieces] == [240, 11]
    assert "".join(pieces) == text
    words = "the quick brown fox jumps over the lazy dog and quickly runs away".split()
    for limit in (1, 2, 7, 240, 1920):
        for n in (0, 1, 50, 900):
            t = " ".join(words[i % len(words)] for i in range(n))
            p = chunk_text(t, limit)
            assert p and all(len(x) <= limit for x in p)
            assert "".join(p) == t


def test_chunk_json_text_fits_escaped_bytes():
    text = 'He said, "no."\n' * 200
    pieces = chunk_json_text(text, 500)
    assert "".join(pieces) == text
    assert all(json_len(p) <= 500 for p in pieces)
    assert chunk_json_text("", 100) == [""]
    assert chunk_json_text("plain", 100) == ["plain"]


# ------------------------------------------------------------------ lists

async def _walk_pages(screen: ListScreen, host: Host) -> list[list[str]]:
    """Ids shown page by page, turning pages through More... as the device does."""
    show = screen.to_show(host.device)
    rows = [it.id for it in show.items]
    pages = [[r for r in rows if r not in (MORE_ID, PREV_ID)]]
    assert len(show.items) <= screen.page_size(host.device)
    while rows and rows[-1] == MORE_ID:
        await screen.handle_select(len(rows) - 1, MORE_ID)
        sent = host.sent[-1]
        assert isinstance(sent, M.ListItems)
        rows = [it.id for it in sent.items]
        assert len(rows) <= screen.page_size(host.device)
        assert rows[0] == PREV_ID
        pages.append([r for r in rows if r not in (MORE_ID, PREV_ID)])
    return pages


@pytest.mark.asyncio
@pytest.mark.parametrize("list_max,n", [(16, 20), (16, 31), (16, 40), (16, 45), (8, 15), (8, 16), (8, 30)])
async def test_list_pages_show_every_item_exactly_once(list_max: int, n: int):
    host = Host(caps={"list_max": list_max})
    items = [Item(id=f"i{k}", label=f"Item {k}") for k in range(n)]
    screen = ListScreen("Big", items)
    host.bind(screen)
    pages = await _walk_pages(screen, host)
    shown = [i for page in pages for i in page]
    assert shown == [it.id for it in items]              # every item once, in order
    for page_no, page in enumerate(pages):
        for item_id in page:
            index = int(item_id[1:])
            assert screen._page_of(index, host.device) == page_no
    # the cursor lands on the right row on the right page
    for index in (0, n // 2, n - 2, n - 1):
        await screen.set_sel(index)
        last = host.sent[-1]
        if isinstance(last, M.ListItems):
            assert last.items[last.sel].id == f"i{index}"
        else:
            start, _, has_prev, _ = screen._layout(host.device)
            assert isinstance(last, M.ListSel) and last.idx == index - start + (1 if has_prev else 0)


@pytest.mark.asyncio
async def test_list_item_29_of_31_is_reachable_and_patchable():
    host = Host(caps={"list_max": 32})
    items = [Item(id=f"i{k}", label=f"Note {k}") for k in range(31)]
    screen = ListScreen("Notes", items)
    host.bind(screen)
    await screen.set_sel(29)
    page = host.sent[-1]
    assert isinstance(page, M.ListItems) and page.items[page.sel].id == "i29"
    await screen.set_item(29, value="new")
    assert isinstance(host.sent[-1], M.ListItem) and host.sent[-1].value == "new"
    idx = next(i for i, it in enumerate(page.items) if it.id == "i29")
    assert screen._absolute(idx, host.device) == 29


@pytest.mark.asyncio
@pytest.mark.parametrize("max_msg", [2048, 1024, 512])
async def test_list_pages_by_bytes_not_only_by_count(max_msg: int):
    host = Host(caps={"max_msg": max_msg})
    items = [Item(id=f"20261201-0915{k:02d}-" + "x" * 40, label="L" * 36, value="12-28") for k in range(60)]
    screen = ListScreen("Notes", items)
    host.bind(screen)
    show = screen.to_show(host.device)
    assert wire_len(show) <= max_msg                     # Host.send would raise too, but say it explicitly
    pages = await _walk_pages(screen, host)              # every list.items went through Host.send (enforces max_msg)
    assert [i for page in pages for i in page] == [it.id for it in items]
    for sent in host.sent:
        assert wire_len(sent) <= max_msg
    # 15 long-titled notes plus the New row: exactly the case that closed the app
    rows = [Item(id="__new__", label="+ New recording")] + items[:15]
    screen = ListScreen("Notes", rows)
    host.bind(screen)
    assert wire_len(screen.to_show(host.device)) <= max_msg


@pytest.mark.asyncio
async def test_list_set_item_resends_the_page_when_a_row_widens():
    host = Host(caps={"max_msg": 512})
    items = [Item(id=f"i{k}", label="short") for k in range(12)]
    screen = ListScreen("Big", items)
    host.bind(screen)
    before = screen.page_size(host.device)
    await screen.set_item(3, label="A" * 36, value="V" * 12)
    assert screen.page_size(host.device) < before
    assert isinstance(host.sent[-1], M.ListItems)         # layout moved: whole page, not a misaligned list.item
    assert all(wire_len(m) <= 512 for m in host.sent)


@pytest.mark.asyncio
async def test_list_sel_across_pages_sends_the_page_and_wrong_id_is_ignored():
    host = Host(caps={"list_max": 32})
    chosen = []
    items = [Item(id=f"i{k}", label=f"Item {k}") for k in range(40)]
    screen = ListScreen("Big", items, on_select=lambda s, i, it: chosen.append(i))
    host.bind(screen)
    await screen.set_sel(20)
    page = host.sent[-1]
    assert isinstance(page, M.ListItems) and screen.page == 1 and page.items[page.sel].id == "i20"
    await screen.set_sel(3)
    assert isinstance(host.sent[-1], M.ListItems) and screen.page == 0 and host.sent[-1].items[3].id == "i3"
    assert await screen.handle_select(1, "wrong-id") is True
    assert chosen == []


def test_screen_keys_are_sent_when_set():
    host = Host()
    screen = TextScreen("T", keys=["up", "down"])
    host.bind(screen)
    assert screen.to_show(host.device).to_dict()["keys"] == ["up", "down"]
    plain = TextScreen("T")
    host.bind(plain)
    assert "keys" not in plain.to_show(host.device).to_dict()


# ------------------------------------------------------------------- text

@pytest.mark.asyncio
async def test_text_set_body_counts_escaped_bytes():
    host = Host()
    screen = TextScreen("Chat")
    host.bind(screen)
    body = 'He said, "no."\n' * 200                     # quotes and newlines double on the wire
    await screen.set_body(body)                          # Host.send enforces max_msg
    assert isinstance(host.sent[0], M.TextBody)
    assert host.sent[0].body + "".join(m.text for m in host.sent[1:]) == body
    host.sent.clear()
    await screen.set_body("\n".join(f"- {i}. short" for i in range(400)))
    assert host.sent[0].body + "".join(m.text for m in host.sent[1:]) == screen.body


def test_text_show_counts_escaped_bytes():
    host = Host()
    screen = TextScreen("Chat", body='"\n' * 890, footer="Hold to talk")   # 1780 raw bytes, 3560 escaped
    host.bind(screen)
    show = screen.to_show(host.device)
    M.encode_dict(show.to_dict(), max_bytes=host.device.max_msg)          # must fit
    assert show.body == ""
    asyncio.run(screen.after_show(host.device))
    assert "".join(m.text for m in host.sent) == screen.body
    small = TextScreen("Chat", body='"\n' * 400)                          # 1600 escaped: fits inline
    host.bind(small)
    assert small.to_show(host.device).body == small.body


# -------------------------------------------------------------- recording

def test_recording_show_clips_lines_and_fits_max_msg():
    long_lines = ["w" * 319] * 6
    host = Host()
    screen = RecordingScreen("Recording", lines=long_lines, hint="press to stop")
    host.bind(screen)
    show = screen.to_show(host.device)
    show.encode(max_bytes=host.device.max_msg)
    assert all(len(x) <= L.MAX_REC_LINE for x in show.to_dict()["lines"])
    assert len(show.lines) == 6
    host = Host(caps={"rec_lines": 16})
    screen = RecordingScreen("Recording", lines=["w" * 200] * 16)
    host.bind(screen)
    screen.to_show(host.device).encode(max_bytes=2048)
    host = Host(caps={"rec_lines": 20})
    screen = RecordingScreen("Recording", lines=["w" * 50] * 20)
    host.bind(screen)
    show = screen.to_show(host.device)
    show.validate()
    assert len(show.lines) <= L.MAX_LIST_ITEMS_PER_MESSAGE
    host = Host(caps={"max_msg": 512})
    screen = RecordingScreen("Recording", lines=long_lines)
    host.bind(screen)
    show = screen.to_show(host.device)
    show.encode(max_bytes=512)
    assert 1 <= len(show.lines) < 6                      # the oldest lines were dropped to fit


@pytest.mark.asyncio
async def test_recording_set_lines_keeps_the_model_and_fits_the_device():
    host = Host(caps={"rec_lines": 3})
    screen = RecordingScreen("Rec")
    host.bind(screen)
    await screen.set_lines(["a", "b", "c", "d"])
    assert isinstance(host.sent[-1], M.RecLines) and host.sent[-1].lines == ["b", "c", "d"]
    assert screen.lines == ["a", "b", "c", "d"]
    host = Host(caps={"max_msg": 512, "rec_lines": 6})
    screen = RecordingScreen("Rec")
    host.bind(screen)
    await screen.set_lines(["w" * 319] * 6)              # Host.send enforces max_msg
    sent = host.sent[-1]
    assert isinstance(sent, M.RecLines) and 1 <= len(sent.lines) < 6
    assert all(len(x) <= L.MAX_REC_LINE for x in sent.to_dict()["lines"])


def test_screen_show_clips_recording_lines_at_the_protocol_layer():
    show = M.ScreenShow(sid=1, type="recording", lines=["x" * 300, "y"])
    lines = show.to_dict()["lines"]
    assert len(lines[0]) == L.MAX_REC_LINE and lines[0].endswith(L.ELLIPSIS) and lines[1] == "y"

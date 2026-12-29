"""Screen models an app shows on the device.

A screen is a plain object. Once it is bound to a session and is the top
screen, its update methods send the matching patch message; otherwise they
only mutate the model, and the next ``screen.show`` carries the full state.
Every string goes through the ASCII fallback and the size limits before it
is sent, and every message a screen builds is sized against the device's
``max_msg`` (lists page by bytes as well as rows, text bodies count their
JSON escapes, recording tails drop their oldest lines).
"""

from __future__ import annotations

import asyncio
import inspect
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional, Protocol

from .device import DeviceInfo
from .protocol import limits as L
from .protocol import messages as M
from .util.text import ascii_fallback, chunk_json_text, chunk_text, json_len

Callback = Callable[..., Any]

MORE_ID = "__more__"
PREV_ID = "__prev__"

#: Headroom kept under ``device.max_msg`` when a screen sizes a message.
SHOW_MARGIN = 64
#: Headroom under ``max_msg`` for a text body inside screen.show (envelope: 24-char title, 40-char footer, keys).
TEXT_SHOW_MARGIN = 256


def wire_len(msg: M.Message) -> int:
    """Bytes ``msg`` takes on the wire (what ``Session.send`` enforces)."""
    return len(M.encode_dict(msg.to_dict(), max_bytes=1 << 30))


async def call_maybe_async(cb: Callback | None, *args: Any) -> Any:
    if cb is None:
        return None
    result = cb(*args)
    if inspect.isawaitable(result):
        return await result
    return result


class ScreenHost(Protocol):
    """What a screen needs from its session."""

    device: DeviceInfo

    async def send(self, msg: M.Message) -> None: ...

    def is_top(self, screen: "Screen") -> bool: ...


class Screen:
    """Base of every screen. ``type`` matches the protocol screen type."""

    type: str = ""

    def __init__(self, title: str, *, ptt: str = "off", keys: list[str] | None = None,
                 on_select: Callback | None = None, on_key: Callback | None = None,
                 on_tap: Callback | None = None, on_ptt: Callback | None = None,
                 on_back: Callback | None = None) -> None:
        self.title = title
        self.ptt = ptt
        self.keys = list(keys or [])
        self.on_select = on_select
        self.on_key = on_key
        self.on_tap = on_tap
        self.on_ptt = on_ptt
        self.on_back = on_back
        self.sid: int | None = None
        self.app: Any = None
        self._host: ScreenHost | None = None

    # -- binding

    def bind(self, host: ScreenHost, sid: int, app: Any = None) -> None:
        self._host, self.sid, self.app = host, sid, app

    def unbind(self) -> None:
        self._host, self.sid = None, None

    @property
    def bound(self) -> bool:
        return self._host is not None and self.sid is not None

    @property
    def active(self) -> bool:
        return self.bound and self._host.is_top(self)  # type: ignore[union-attr]

    @property
    def device(self) -> DeviceInfo | None:
        return self._host.device if self._host else None

    def _max_msg(self) -> int:
        return self.device.max_msg if self.device else L.MAX_JSON_BYTES

    async def _send(self, msg: M.Message) -> None:
        if self.active:
            await self._host.send(msg)  # type: ignore[union-attr]

    # -- what the session sends

    def to_show(self, device: DeviceInfo) -> M.ScreenShow:
        raise NotImplementedError

    def _base_show(self, device: DeviceInfo) -> dict[str, Any]:
        assert self.sid is not None
        return dict(sid=self.sid, type=self.type, title=ascii_fallback(self.title),
                    ptt=self.ptt if self.ptt != "off" else None, keys=self.keys or None)

    # -- events from the device, dispatched by the session

    async def handle_select(self, idx: int, item_id: str) -> bool:
        """Return True when the screen consumed the event itself."""
        return False

    async def handle_key(self, key: str) -> bool:
        return False

    async def set_title(self, title: str) -> None:
        self.title = title
        if self.sid is not None:
            await self._send(M.TextTitle(sid=self.sid, title=ascii_fallback(title)))


@dataclass
class Item:
    id: str
    label: str
    value: str | None = None
    data: Any = None

    def to_wire(self) -> M.ListItemData:
        return M.ListItemData(id=self.id, label=ascii_fallback(self.label),
                              value=ascii_fallback(self.value) if self.value is not None else None)


_NAV_ROWS = (M.ListItemData(id=PREV_ID, label="Previous..."), M.ListItemData(id=MORE_ID, label="More..."))


def _row_bytes(row: M.ListItemData) -> int:
    return len(M.encode_dict(row.to_dict(), max_bytes=1 << 30)) + 1      # + the separating comma


class ListScreen(Screen):
    """A menu. Pages itself to what the device can show, by rows and by
    encoded bytes; selecting the "More..." or "Previous..." rows turns pages
    without bothering the app. ``on_select(screen, index, item)`` receives
    the absolute index.

    Item ids travel unclipped (the device echoes them on ``ev.select`` and
    the app looks them up), so apps must keep them short.
    """

    type = "list"

    def __init__(self, title: str, items: list[Item] | None = None, *, sel: int = 0, **kw: Any) -> None:
        super().__init__(title, **kw)
        self.items: list[Item] = list(items or [])
        self.sel = sel
        self.page = 0

    # -- paging

    def _show_overhead(self) -> int:
        """Bytes of this list's screen.show with no rows, at the largest sid and sel."""
        base = dict(sid=65535, type=self.type, title=ascii_fallback(self.title),
                    ptt=self.ptt if self.ptt != "off" else None, keys=self.keys or None)
        return wire_len(M.ScreenShow(**base, items=[], sel=65535)) + 8

    def page_size(self, device: DeviceInfo | None) -> int:
        """Rows per page (items plus navigation rows): the smaller of what
        the device shows, the per-message item cap, and what fits under the
        device's ``max_msg`` when every row were as wide as the widest."""
        size = min(device.list_max if device else L.DEFAULT_LIST_MAX, L.MAX_LIST_ITEMS_PER_MESSAGE)
        max_msg = device.max_msg if device else L.MAX_JSON_BYTES
        widest = max([_row_bytes(it.to_wire()) for it in self.items] + [_row_bytes(r) for r in _NAV_ROWS])
        size = min(size, (max_msg - self._show_overhead()) // widest)
        return max(3, size)                        # Previous + one item + More must fit

    def _page_bounds(self, device: DeviceInfo | None) -> list[tuple[int, int]]:
        """``(start, end)`` of every page. Page 0 keeps a row for More...,
        middle pages one for Previous... and one for More..., the last page
        one for Previous... only. Every page shows at least one item and
        every item appears on exactly one page."""
        size = self.page_size(device)
        n = len(self.items)
        if n <= size:
            return [(0, n)]
        pages: list[tuple[int, int]] = []
        start, first = 0, True
        while start < n:
            room = size - (0 if first else 1)          # Previous... row
            if n - start <= room:
                pages.append((start, n))                # last page, no More...
                break
            room = max(1, room - 1)                     # More... row
            pages.append((start, start + room))
            start += room
            first = False
        return pages

    def _layout(self, device: DeviceInfo | None) -> tuple[int, int, bool, bool]:
        """Return (start, end, has_prev, has_more) for the current page."""
        pages = self._page_bounds(device)
        self.page = max(0, min(self.page, len(pages) - 1))
        start, end = pages[self.page]
        return start, end, self.page > 0, end < len(self.items)

    def _wire_items(self, device: DeviceInfo | None) -> tuple[list[M.ListItemData], int]:
        start, end, has_prev, has_more = self._layout(device)
        rows: list[M.ListItemData] = []
        if has_prev:
            rows.append(M.ListItemData(id=PREV_ID, label="Previous..."))
        rows.extend(it.to_wire() for it in self.items[start:end])
        if has_more:
            rows.append(M.ListItemData(id=MORE_ID, label="More..."))
        sel = 0
        if self.items:
            self.sel = max(0, min(self.sel, len(self.items) - 1))
            if start <= self.sel < end:
                sel = self.sel - start + (1 if has_prev else 0)
        return rows, sel

    def _page_of(self, index: int, device: DeviceInfo | None) -> int:
        pages = self._page_bounds(device)
        for page, (start, end) in enumerate(pages):
            if start <= index < end:
                return page
        return max(0, len(pages) - 1)

    def _absolute(self, idx: int, device: DeviceInfo | None) -> int | None:
        start, end, has_prev, _ = self._layout(device)
        offset = idx - (1 if has_prev else 0)
        absolute = start + offset
        if offset < 0 or absolute >= end:
            return None
        return absolute

    # -- show and updates

    def to_show(self, device: DeviceInfo) -> M.ScreenShow:
        rows, sel = self._wire_items(device)
        return M.ScreenShow(**self._base_show(device), items=rows, sel=sel)

    async def set_items(self, items: list[Item], sel: int | None = None) -> None:
        self.items = list(items)
        if sel is not None:
            self.sel = sel
        self.sel = max(0, min(self.sel, max(0, len(self.items) - 1)))
        self.page = self._page_of(self.sel, self.device)
        await self._send_page()

    async def _send_page(self) -> None:
        if self.sid is None:
            return
        rows, sel = self._wire_items(self.device)
        await self._send(M.ListItems(sid=self.sid, items=rows, sel=sel))

    async def set_item(self, index: int, label: str | None = None, value: str | None = None) -> None:
        if not 0 <= index < len(self.items):
            return
        before = self.page_size(self.device)
        item = self.items[index]
        if label is not None:
            item.label = label
        if value is not None:
            item.value = value
        if self.sid is None:
            return
        if self.page_size(self.device) != before:      # a wider row moved the page boundaries
            self.page = self._page_of(self.sel, self.device)
            await self._send_page()
            return
        start, end, has_prev, _ = self._layout(self.device)
        if start <= index < end:
            await self._send(M.ListItem(sid=self.sid, idx=index - start + (1 if has_prev else 0),
                                        label=ascii_fallback(label) if label is not None else None,
                                        value=ascii_fallback(value) if value is not None else None))

    async def set_sel(self, index: int) -> None:
        if not self.items:
            return
        self.sel = max(0, min(index, len(self.items) - 1))
        page = self._page_of(self.sel, self.device)
        if page != self.page:
            self.page = page
            await self._send_page()
            return
        start, _, has_prev, _ = self._layout(self.device)
        if self.sid is not None:
            await self._send(M.ListSel(sid=self.sid, idx=self.sel - start + (1 if has_prev else 0)))

    def selected_item(self) -> Item | None:
        return self.items[self.sel] if self.items else None

    # -- events

    async def handle_select(self, idx: int, item_id: str) -> bool:
        if item_id == MORE_ID:
            self.page += 1
            start, _, has_prev, _ = self._layout(self.device)
            self.sel = start
            await self._send_page()
            return True
        if item_id == PREV_ID:
            self.page = max(0, self.page - 1)
            start, _, _, _ = self._layout(self.device)
            self.sel = start
            await self._send_page()
            return True
        absolute = self._absolute(idx, self.device)
        if absolute is None:
            return True                             # stale row, nothing to tell the app
        self.sel = absolute
        item = self.items[absolute]
        if item_id != item.id:
            return True
        await call_maybe_async(self.on_select, self, absolute, item)
        return True


class TextScreen(Screen):
    """A page of text that can stream in. The brain-side ``body`` mirrors
    what the device keeps (trimmed to its ``text_cap``)."""

    type = "text"

    def __init__(self, title: str, body: str = "", *, footer: str = "", follow: bool = True, **kw: Any) -> None:
        super().__init__(title, **kw)
        self.body = body
        self.footer = footer
        self.follow = follow

    def _body_fits_show(self, device: DeviceInfo) -> bool:
        return json_len(ascii_fallback(self.body)) <= device.max_msg - TEXT_SHOW_MARGIN

    def to_show(self, device: DeviceInfo) -> M.ScreenShow:
        # A body too big for one message is sent by after_show in pieces.
        body = ascii_fallback(self.body) if self._body_fits_show(device) else ""
        return M.ScreenShow(**self._base_show(device), body=body,
                            footer=ascii_fallback(self.footer) or None, follow=self.follow or None)

    async def after_show(self, device: DeviceInfo) -> None:
        """Send the part of the body that did not fit into ``screen.show``."""
        if self.body and not self._body_fits_show(device):
            for piece in chunk_text(ascii_fallback(self.body), L.MAX_TEXT_APPEND):
                if self.sid is not None:
                    await self._send(M.TextAppend(sid=self.sid, text=piece))

    def _trim(self) -> None:
        cap = self.device.text_cap if self.device else L.DEFAULT_TEXT_CAP
        if len(self.body) <= cap:
            return
        cut = len(self.body) - cap
        nl = self.body.find("\n", cut)
        self.body = self.body[nl + 1:] if 0 <= nl < len(self.body) - 1 else self.body[cut:]

    async def append(self, text: str) -> None:
        if not text:
            return
        self.body += text
        self._trim()
        if self.sid is None:
            return
        for piece in chunk_text(ascii_fallback(text), L.MAX_TEXT_APPEND):
            await self._send(M.TextAppend(sid=self.sid, text=piece))

    async def set_body(self, body: str) -> None:
        self.body = body
        self._trim()
        if self.sid is None:
            return
        text = ascii_fallback(self.body)
        envelope = wire_len(M.TextBody(sid=self.sid, body=""))
        pieces = chunk_json_text(text, self._max_msg() - envelope - 8) if text else [""]
        await self._send(M.TextBody(sid=self.sid, body=pieces[0]))
        for piece in pieces[1:]:
            for small in chunk_text(piece, L.MAX_TEXT_APPEND):
                await self._send(M.TextAppend(sid=self.sid, text=small))

    async def set_footer(self, footer: str) -> None:
        self.footer = footer
        if self.sid is not None:
            await self._send(M.TextFooter(sid=self.sid, footer=ascii_fallback(footer)))


class MeterScreen(Screen):
    type = "meter"

    def __init__(self, title: str, *, label: str = "", value: int = 0, mode: str = "progress",
                 text: str = "", **kw: Any) -> None:
        super().__init__(title, **kw)
        self.label, self.value, self.mode, self.text = label, value, mode, text

    def to_show(self, device: DeviceInfo) -> M.ScreenShow:
        return M.ScreenShow(**self._base_show(device), label=ascii_fallback(self.label),
                            value=max(0, min(100, int(self.value))), mode=self.mode,
                            text=ascii_fallback(self.text) or None)

    async def set(self, value: int | None = None, label: str | None = None, text: str | None = None) -> None:
        if value is not None:
            self.value = max(0, min(100, int(value)))
        if label is not None:
            self.label = label
        if text is not None:
            self.text = text
        if self.sid is not None:
            await self._send(M.MeterSet(sid=self.sid, value=self.value if value is not None else None,
                                        label=ascii_fallback(label) if label is not None else None,
                                        text=ascii_fallback(text) if text is not None else None))


class RecordingScreen(Screen):
    """Keeps the full transcript; the device only ever sees the tail, with
    every line clipped to the protocol's line limit and as many lines as
    fit the device's ``max_msg``."""

    type = "recording"

    def __init__(self, title: str, *, state: str = "recording", elapsed_ms: int = 0,
                 lines: list[str] | None = None, hint: str = "", **kw: Any) -> None:
        super().__init__(title, **kw)
        self.state = state
        self.elapsed_ms = elapsed_ms
        self.lines: list[str] = list(lines or [])
        self.hint = hint

    def _tail(self, device: DeviceInfo | None) -> list[str]:
        n = min(device.rec_lines if device else L.DEFAULT_REC_LINES, L.MAX_LIST_ITEMS_PER_MESSAGE)
        return [M.clip(ascii_fallback(x), L.MAX_REC_LINE) or "" for x in self.lines[-n:]]

    def to_show(self, device: DeviceInfo) -> M.ScreenShow:
        tail = self._tail(device)
        while True:
            msg = M.ScreenShow(**self._base_show(device), state=self.state, elapsed_ms=self.elapsed_ms,
                               lines=tail, hint=ascii_fallback(self.hint) or None)
            if not tail or wire_len(msg) <= device.max_msg - SHOW_MARGIN:
                return msg
            tail = tail[1:]                        # drop the oldest line until the message fits

    async def add_line(self, text: str, replace: bool = False) -> None:
        if replace and self.lines:
            self.lines[-1] = text
        else:
            self.lines.append(text)
        if self.sid is not None:
            await self._send(M.RecLine(sid=self.sid, text=ascii_fallback(text), replace=replace))

    async def set_lines(self, lines: list[str]) -> None:
        self.lines = list(lines)
        if self.sid is None:
            return
        tail = self._tail(self.device)
        budget = self._max_msg() - SHOW_MARGIN
        while tail and wire_len(M.RecLines(sid=self.sid, lines=tail)) > budget:
            tail = tail[1:]
        await self._send(M.RecLines(sid=self.sid, lines=tail))

    async def set_state(self, state: str, hint: str | None = None) -> None:
        self.state = state
        if hint is not None:
            self.hint = hint
        if self.sid is not None:
            await self._send(M.RecState(sid=self.sid, state=state,
                                        hint=ascii_fallback(hint) if hint is not None else None))


@dataclass
class Popup:
    text: str
    kind: str = "toast"
    ok: str | None = None
    cancel: str | None = None
    timeout_ms: int | None = None
    pid: int | None = None
    result: Optional["asyncio.Future[str]"] = field(default=None, repr=False)
    owner: Any = field(default=None, repr=False)        # the app whose callback awaits a confirm
    shown_at: float | None = field(default=None, repr=False)  # clock seconds when it was (last) sent

    def to_show(self) -> M.PopupShow:
        assert self.pid is not None
        return M.PopupShow(pid=self.pid, text=ascii_fallback(self.text), kind=self.kind,
                           ok=ascii_fallback(self.ok) if self.ok else None,
                           cancel=ascii_fallback(self.cancel) if self.cancel else None,
                           timeout_ms=self.timeout_ms)

    def expired(self, now: float) -> bool:
        """A toast whose timeout has passed since it was shown."""
        return (self.kind == "toast" and self.timeout_ms is not None and self.shown_at is not None
                and (now - self.shown_at) * 1000.0 >= self.timeout_ms)


@dataclass
class StatusBar:
    text: str = ""
    busy: bool = False

    def diff(self, text: str | None, busy: bool | None) -> M.StatusSet | None:
        changed: dict[str, Any] = {}
        if text is not None and text != self.text:
            self.text = text
            changed["text"] = ascii_fallback(text)
        if busy is not None and busy != self.busy:
            self.busy = busy
            changed["busy"] = busy
        if not changed:
            return None
        return M.StatusSet(**changed)

    def full(self) -> M.StatusSet:
        return M.StatusSet(text=ascii_fallback(self.text), busy=self.busy)


__all__ = ["Screen", "ListScreen", "TextScreen", "MeterScreen", "RecordingScreen", "Popup",
           "StatusBar", "Item", "ScreenHost", "call_maybe_async", "wire_len", "MORE_ID", "PREV_ID",
           "SHOW_MARGIN", "TEXT_SHOW_MARGIN"]

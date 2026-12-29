"""A tkinter window that looks roughly like the device: 368x448, black,
white monospace text, a selection frame. Keys: Up/Down = buttons, Enter =
select (hold for push-to-talk), Backspace/Escape = back, L = long press,
Space held = push-to-talk, click = tap."""

from __future__ import annotations

from typing import Callable

from .device_model import DeviceModel

W, H = 368, 448
MARGIN_X, MARGIN_Y = 28, 24
LINE_H = 24
FONT = ("Consolas", 14)
FONT_SMALL = ("Consolas", 11)


class WindowRenderer:
    def __init__(self, model: DeviceModel, *, on_ptt_down: Callable[[], None] | None = None,
                 on_ptt_up: Callable[[], None] | None = None, title: str = "pocket-sim") -> None:
        import tkinter as tk  # imported here so headless runs never need it

        self.tk = tk
        self.model = model
        self.on_ptt_down = on_ptt_down
        self.on_ptt_up = on_ptt_up
        self.root = tk.Tk()
        self.root.title(title)
        self.root.resizable(False, False)
        self.canvas = tk.Canvas(self.root, width=W, height=H, bg="black", highlightthickness=0)
        self.canvas.pack()
        self.info = tk.Label(self.root, text="", anchor="w", font=FONT_SMALL)
        self.info.pack(fill="x")
        self.alive = True
        self.last_event = ""
        self._space_down = False
        self._enter_down = False
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.bind("<Up>", lambda e: self._press("up"))
        self.root.bind("<Down>", lambda e: self._press("down"))
        self.root.bind("<BackSpace>", lambda e: self._press("back"))
        self.root.bind("<Escape>", lambda e: self._press("back"))
        self.root.bind("<KeyPress-l>", lambda e: self._long())
        self.root.bind("<KeyPress-Return>", lambda e: self._select_down("enter"))
        self.root.bind("<KeyRelease-Return>", lambda e: self._select_up("enter"))
        self.root.bind("<KeyPress-space>", lambda e: self._select_down("space"))
        self.root.bind("<KeyRelease-space>", lambda e: self._select_up("space"))
        self.canvas.bind("<Button-1>", lambda e: self._tap(e.x, e.y))

    # -- input

    def _press(self, key: str) -> None:
        self.last_event = key
        self.model.press(key)

    def _long(self) -> None:
        self.last_event = "long"
        self.model.long_press()

    def _select_down(self, source: str) -> None:
        flag = "_space_down" if source == "space" else "_enter_down"
        if getattr(self, flag):
            return                                  # key auto-repeat
        setattr(self, flag, True)
        self.last_event = f"{source} down"
        self.model.select_down()
        if self.on_ptt_down is not None:
            self.on_ptt_down()

    def _select_up(self, source: str) -> None:
        flag = "_space_down" if source == "space" else "_enter_down"
        setattr(self, flag, False)
        self.last_event = f"{source} up"
        self.model.select_up()
        if self.on_ptt_up is not None:
            self.on_ptt_up()

    def _tap(self, x: int, y: int) -> None:
        lx, ly = x // 2, y // 2                     # window is the panel; the device thinks in logical px
        self.last_event = f"tap {lx},{ly}"
        self.model.tap(lx, ly)

    def _on_close(self) -> None:
        self.alive = False

    # -- drawing

    def draw(self) -> None:
        if not self.alive:
            return
        c = self.canvas
        c.delete("all")
        m = self.model
        link = "LINK" if m.connected else "----"
        c.create_text(MARGIN_X, 8, text=link, fill="white", anchor="nw", font=FONT_SMALL)
        c.create_text(W // 2, 8, text=m.status.get("text", ""), fill="white", anchor="n", font=FONT_SMALL)
        busy = "..." if m.status.get("busy") else ""
        batt = m.battery.get("pct", -1)
        right = busy + (" USB" if batt in (-1, None) else f" {batt}%")
        c.create_text(W - MARGIN_X, 8, text=right, fill="white", anchor="ne", font=FONT_SMALL)
        c.create_line(MARGIN_X, 30, W - MARGIN_X, 30, fill="#888")
        s = m.screen
        y = 40
        if s is None:
            c.create_text(W // 2, H // 2, text="disconnected" if not m.connected else "", fill="white", font=FONT)
        else:
            c.create_text(MARGIN_X, y, text=s.title.upper(), fill="white", anchor="nw", font=FONT_SMALL)
            y += 28
            if s.type == "list":
                for row, item in enumerate(s.items[s.top:s.top + 12], start=s.top):
                    label = item.get("label", "")
                    value = item.get("value")
                    if row == s.sel:
                        width = min(W - 2 * MARGIN_X, 10 * len(label) + 16)
                        c.create_rectangle(MARGIN_X - 4, y - 2, MARGIN_X - 4 + width, y + LINE_H - 4,
                                           outline="white", width=2)
                    c.create_text(MARGIN_X + 4, y + 1, text=label, fill="white", anchor="nw", font=FONT)
                    if value:
                        c.create_text(W - MARGIN_X - 8, y + 1, text=value, fill="#bbb", anchor="ne", font=FONT)
                    y += LINE_H
            elif s.type == "text":
                for line in m.visible_lines()[:13]:
                    c.create_text(MARGIN_X, y, text=line[:30], fill="white", anchor="nw", font=FONT)
                    y += LINE_H - 2
                if s.footer:
                    c.create_text(MARGIN_X, H - 40, text=s.footer, fill="#bbb", anchor="nw", font=FONT_SMALL)
            elif s.type == "meter":
                c.create_text(MARGIN_X, y, text=f"{s.label} {s.value}%", fill="white", anchor="nw", font=FONT)
                y += 36
                bar_w = W - 2 * MARGIN_X
                c.create_rectangle(MARGIN_X, y, MARGIN_X + bar_w, y + 18, outline="white")
                c.create_rectangle(MARGIN_X, y, MARGIN_X + bar_w * s.value // 100, y + 18, fill="white", outline="white")
                c.create_text(W // 2, y + 50, text=s.text, fill="white", font=("Consolas", 28))
            elif s.type == "recording":
                secs = m.elapsed_ms() // 1000
                c.create_text(W // 2, y, text=f"{secs // 60:02d}:{secs % 60:02d}", fill="white", anchor="n",
                              font=("Consolas", 28))
                y += 48
                c.create_text(MARGIN_X, y, text=s.state.upper(), fill="#bbb", anchor="nw", font=FONT_SMALL)
                y += 24
                for line in s.lines[-6:]:
                    c.create_text(MARGIN_X, y, text=line[:30], fill="white", anchor="nw", font=FONT_SMALL)
                    y += 20
                if s.hint:
                    c.create_text(MARGIN_X, H - 40, text=s.hint, fill="#bbb", anchor="nw", font=FONT_SMALL)
        p = m.popup
        if p is not None:
            x0, y0, x1, y1 = MARGIN_X, H // 2 - 50, W - MARGIN_X, H // 2 + 50
            c.create_rectangle(x0, y0, x1, y1, fill="black", outline="white", width=2)
            c.create_text((x0 + x1) // 2, y0 + 30, text=p.text[:40], fill="white", font=FONT, width=x1 - x0 - 20)
            if p.kind == "confirm":
                for label, focus, x in ((p.ok, "ok", x0 + 60), (p.cancel, "cancel", x1 - 60)):
                    if p.focus == focus:
                        c.create_rectangle(x - 40, y1 - 34, x + 40, y1 - 8, outline="white")
                    c.create_text(x, y1 - 21, text=label, fill="white", font=FONT_SMALL)
        buffered = int(m.play.buffered_ms) if m.play else 0
        self.info.config(text=f"{link}  buffered {buffered} ms  last: {self.last_event}")

    def pump(self) -> None:
        """Process window events; call every tick from the asyncio loop."""
        if self.alive:
            try:
                self.root.update()
            except self.tk.TclError:
                self.alive = False

    def close(self) -> None:
        if self.alive:
            self.alive = False
            try:
                self.root.destroy()
            except self.tk.TclError:
                pass

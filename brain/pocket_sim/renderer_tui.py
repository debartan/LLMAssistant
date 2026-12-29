"""Plain-text rendering of a ``DeviceModel`` for headless runs and logs."""

from __future__ import annotations

from .device_model import DeviceModel

WIDTH = 32


def render_lines(model: DeviceModel, rows: int = 14) -> list[str]:
    """The screen as text lines (status bar, title, body, popup)."""
    link = "LINK" if model.connected else "----"
    status = model.status.get("text", "")
    busy = "*" if model.status.get("busy") else " "
    lines = [f"{link} {status:<12}{busy}{'':>{max(0, WIDTH - 19)}}"[:WIDTH]]
    s = model.screen
    if s is None:
        lines.append("")
        lines.append("  disconnected" if not model.connected else "  (no screen)")
    else:
        lines.append(f"[{s.title}]")
        if s.type == "list":
            for row, item in enumerate(s.items[s.top:s.top + rows], start=s.top):
                cursor = ">" if row == s.sel else " "
                value = f" {item.get('value')}" if item.get("value") else ""
                lines.append(f"{cursor} {item.get('label', '')}{value}"[:WIDTH])
        elif s.type == "text":
            lines.extend(line[:WIDTH] for line in model.visible_lines()[:rows])
            lines.append(f"-- {s.footer}" if s.footer else "")
        elif s.type == "meter":
            filled = int(round(s.value / 100 * (WIDTH - 2)))
            lines.append(f"{s.label} {s.value}%")
            lines.append("[" + "#" * filled + "." * (WIDTH - 2 - filled) + "]")
            lines.append(s.text)
        elif s.type == "recording":
            secs = model.elapsed_ms() // 1000
            lines.append(f"{s.state.upper()} {secs // 60:02d}:{secs % 60:02d}")
            lines.extend(line[:WIDTH] for line in s.lines[-rows:])
            lines.append(f"-- {s.hint}" if s.hint else "")
    p = model.popup
    if p is not None:
        lines.append("+" + "-" * (WIDTH - 2) + "+")
        lines.append(f"| {p.text[:WIDTH - 4]:<{WIDTH - 4}} |")
        if p.kind == "confirm":
            ok = f"[{p.ok}]" if p.focus == "ok" else f" {p.ok} "
            cancel = f"[{p.cancel}]" if p.focus == "cancel" else f" {p.cancel} "
            lines.append(f"| {ok:<{(WIDTH - 4) // 2}}{cancel:>{(WIDTH - 4) - (WIDTH - 4) // 2}} |")
        lines.append("+" + "-" * (WIDTH - 2) + "+")
    return lines


class TuiRenderer:
    """Prints the screen whenever it changes."""

    def __init__(self, model: DeviceModel, out=None) -> None:
        self.model = model
        self.out = out
        self._last: list[str] | None = None

    def draw(self) -> None:
        lines = render_lines(self.model)
        if lines == self._last:
            return
        self._last = lines
        text = "\n".join(lines)
        print("\n" + text + "\n", file=self.out, flush=True)

    def close(self) -> None:
        return None

"""Device settings from the brain: a list whose rows cycle brightness,
volume and the input mode through ``settings.set``. The device applies a
value and echoes it as ``ev.settings``, which refreshes the rows."""

from __future__ import annotations

from ..screens import Item, ListScreen
from .base import App, register

BRIGHTNESS_STEPS = (30, 60, 80, 100)
VOLUME_STEPS = (40, 55, 70, 85, 100)
# Every v1 input mode; a device offers the subset in
# DeviceInfo.available_input_modes (no touch controller: no touch mode).
INPUT_MODES = ("buttons", "touch", "both")


def _next(value, steps):  # type: ignore[no-untyped-def]
    for step in steps:
        if step > value if isinstance(value, int) else False:
            return step
    return steps[0]


@register
class SettingsApp(App):
    id = "settings"
    title = "Settings"
    description = "Brightness, volume, input mode"

    async def on_start(self) -> None:
        self.screen = ListScreen(self.title, self._items(), on_select=self._select)
        await self.ctx.show(self.screen)
        await self.ctx.status(text="Settings")

    async def on_device_change(self, device) -> None:  # type: ignore[override]
        await self.screen.set_items(self._items(), sel=self.screen.sel)

    def _items(self) -> list[Item]:
        s = self.ctx.device.settings
        b = self.ctx.device.battery
        rows = [
            Item(id="brightness", label="Brightness", value=f"{s.get('brightness', '?')}%"),
            Item(id="volume", label="Volume", value=f"{s.get('volume', '?')}%"),
            Item(id="input_mode", label="Input", value=str(s.get("input_mode", "?"))),
            Item(id="battery", label="Battery",
                 value=("USB" if b.get("pct", -1) in (-1, None) else f"{b.get('pct')}%")
                 + ("+" if b.get("charging") else "")),
            Item(id="firmware", label="Firmware", value=self.ctx.device.fw[:12]),
        ]
        return rows

    async def _select(self, screen: ListScreen, index: int, item: Item) -> None:
        s = self.ctx.device.settings
        if item.id == "brightness":
            await self.ctx.set_device_settings(brightness=_next(s.get("brightness", 0), BRIGHTNESS_STEPS))
        elif item.id == "volume":
            await self.ctx.set_device_settings(volume=_next(s.get("volume", 0), VOLUME_STEPS))
        elif item.id == "input_mode":
            modes = self.ctx.device.available_input_modes
            current = str(s.get("input_mode", "both"))
            idx = modes.index(current) if current in modes else -1
            await self.ctx.set_device_settings(input_mode=modes[(idx + 1) % len(modes)])

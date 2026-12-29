"""The launcher: a list of the registered apps. It is the bottom of every
session's app stack and is not itself registered."""

from __future__ import annotations

from ..screens import Item, ListScreen
from .base import App, Event, registered_apps


class LauncherApp(App):
    id = "launcher"
    title = "Apps"

    async def on_start(self) -> None:
        self.screen = ListScreen(self.title, self._items(), on_select=self._select, on_key=self._key)
        await self.ctx.show(self.screen)
        await self.ctx.status(text="", busy=False)

    async def on_resume(self) -> None:
        await self.ctx.status(text="", busy=False)
        await self.screen.set_items(self._items(), sel=self.screen.sel)

    def _items(self) -> list[Item]:
        return [Item(id=cls.id, label=cls.title or cls.id, data=cls) for cls in registered_apps()]

    async def _select(self, screen: ListScreen, index: int, item: Item) -> None:
        await self.ctx.open(item.id)

    async def _key(self, screen: ListScreen, key: str) -> bool:
        return key == "back"            # nothing above the launcher: swallow back

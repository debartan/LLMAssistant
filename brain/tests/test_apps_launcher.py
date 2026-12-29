import pytest

from pocket_brain.apps import registered_apps
from tests.conftest import Harness


def test_registry_lists_the_built_in_apps_in_launcher_order():
    ids = [cls.id for cls in registered_apps()]
    assert ids[:5] == ["chat", "notes", "pomodoro", "echo", "settings"]


@pytest.mark.asyncio
async def test_launcher_shows_registered_apps_and_opens_them(harness: Harness):
    await harness.connect()
    show = harness.link.last("screen.show")
    labels = {it["id"]: it["label"] for it in show["items"]}
    assert labels["echo"] == "Echo" and labels["settings"] == "Settings"
    await harness.select_app("settings")
    assert harness.link.last("screen.show")["title"] == "Settings"
    await harness.key("back")
    assert harness.link.last("screen.show")["title"] == "Apps"
    assert harness.link.last("screen.show")["sel"] == 4          # cursor kept on Settings


@pytest.mark.asyncio
async def test_unknown_app_id_toasts(harness: Harness):
    await harness.connect()
    await harness.session.open_app("nope")
    assert harness.link.last("popup.show")["text"] == "No app nope"

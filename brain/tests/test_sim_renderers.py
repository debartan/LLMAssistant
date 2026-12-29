"""The simulator's two renderers draw every screen type without error."""

from __future__ import annotations

import pytest

from pocket_sim.device_model import DeviceModel, FakeClock
from pocket_sim.renderer_tui import render_lines


def _model_with_everything() -> DeviceModel:
    sent: list = []
    clock = FakeClock()
    model = DeviceModel(sent.append, clock, dev="r")
    model.start()
    model.handle({"t": "welcome", "proto": 1, "session": "s", "audio": {"mic": "pcm16", "spk": "pcm16"},
                  "keepalive_s": 10, "time": 0, "tz_offset_min": 0})
    model.handle({"t": "status.set", "text": "Chat", "busy": True})
    return model


SCREENS = [
    {"t": "screen.show", "sid": 1, "type": "list", "title": "Apps",
     "items": [{"id": "a", "label": "Echo"}, {"id": "b", "label": "Settings", "value": "3"}], "sel": 1},
    {"t": "screen.show", "sid": 2, "type": "text", "title": "Echo", "body": "Hello\nworld\n", "footer": "Hold to talk",
     "ptt": "hold", "follow": True},
    {"t": "screen.show", "sid": 3, "type": "meter", "title": "Timer", "label": "Focus", "value": 40, "text": "12:00"},
    {"t": "screen.show", "sid": 4, "type": "recording", "title": "Notes", "state": "recording",
     "lines": ["first line", "second line"], "hint": "Press to stop"},
]


@pytest.mark.parametrize("show", SCREENS, ids=[s["type"] for s in SCREENS])
def test_tui_renders_each_screen(show):
    model = _model_with_everything()
    model.handle(show)
    lines = render_lines(model)
    assert lines[0].startswith("LINK")
    assert f"[{show['title']}]" in lines
    assert all(len(line) <= 32 for line in lines)
    model.handle({"t": "popup.show", "pid": 1, "kind": "confirm", "text": "Delete?", "ok": "Yes", "cancel": "No"})
    lines = render_lines(model)
    assert any("Delete?" in line for line in lines) and any("[Yes]" in line for line in lines)


def test_tui_renders_disconnected():
    model = DeviceModel(lambda m: None, FakeClock())
    assert "disconnected" in render_lines(model)[2]


@pytest.mark.parametrize("show", SCREENS, ids=[s["type"] for s in SCREENS])
def test_window_renders_each_screen(show):
    tk = pytest.importorskip("tkinter")
    from pocket_sim.renderer_window import WindowRenderer

    model = _model_with_everything()
    model.handle(show)
    try:
        renderer = WindowRenderer(model, title="test")
    except tk.TclError as exc:                    # no display
        pytest.skip(f"no display: {exc}")
    try:
        renderer.draw()
        renderer.pump()
        model.handle({"t": "popup.show", "pid": 1, "kind": "confirm", "text": "Delete?", "ok": "Yes", "cancel": "No"})
        renderer.draw()
        renderer._tap(100, 100)
        renderer._select_down("space")
        renderer._select_up("space")
        assert renderer.last_event == "space up"
    finally:
        renderer.close()

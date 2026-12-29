"""Regression tests for three rules the firmware review pinned down and the
brain mirrors: JSON nesting is bounded at 16 levels and the session token at
64 characters (section 9), a toasted error never covers a pending popup
(section 7), and the input mode only cycles through modes the device can
run (section 2 ``caps.input``)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from pocket_brain.clock import settle
from pocket_brain.protocol import limits as L
from pocket_brain.protocol import messages as M
from pocket_brain.session import Session
from pocket_brain.transport.base import parse_text
from pocket_sim.device_model import DEFAULT_CAPS, DeviceModel, FakeClock
from tests.conftest import FakeLink, Harness, hello_dict


def nested(depth: int, inner: Any = 1) -> Any:
    """A value whose nesting depth is exactly ``depth``."""
    value = inner
    for _ in range(depth):
        value = [value]
    return value


# ------------------------------------------------------ section 9: depth


def test_limits_match_the_firmware():
    assert L.MAX_JSON_DEPTH == 16
    assert L.MAX_SESSION_TOKEN_CHARS == 64


def test_json_depth_counts_containers_not_scalars():
    assert M.json_depth(1) == 0 and M.json_depth("x") == 0
    assert M.json_depth({}) == 1 and M.json_depth({"t": "ping"}) == 1
    assert M.json_depth({"t": "screen.show", "items": [{"id": "a"}]}) == 3
    assert M.json_depth({"a": nested(15)}) == 16
    assert M.json_depth(nested(900)) == 900                 # iterative: no RecursionError


def test_parse_text_rejects_the_seventeenth_level_as_bad_json():
    ok = parse_text(json.dumps({"t": "ping", "x": nested(15)}))
    assert ok.json is not None and ok.error is None          # depth 16 is allowed
    deep = parse_text(json.dumps({"t": "ping", "x": nested(16)}))
    assert deep.json is None and deep.error == "bad_json"
    assert deep.detail and "16" in deep.detail
    assert parse_text("[1]").error == "bad_json"             # not an object
    assert parse_text("{nope").error == "bad_json"


def test_decode_rejects_the_seventeenth_level_as_bad_json():
    assert isinstance(M.decode(json.dumps({"t": "ping", "x": nested(15)})), M.Ping)
    with pytest.raises(M.ProtocolError) as exc:
        M.decode(json.dumps({"t": "ping", "x": nested(16)}))
    assert exc.value.code == "bad_json"


def test_brain_refuses_to_emit_deeper_json_than_the_device_accepts():
    with pytest.raises(M.ProtocolError) as exc:
        M.encode_dict({"t": "text.body", "x": nested(16)})
    assert exc.value.code == "bad_field" and exc.value.ref == "text.body"
    # Real v1 messages need three levels; the limit leaves headroom.
    show = M.ScreenShow(sid=1, type="list", title="T", items=[M.ListItemData("a", "A", "1")])
    welcome = M.Welcome(proto=1, brain="b", session="s-1", audio={"mic": "pcm16"}, features=["x"])
    for msg in (show, welcome, M.PopupShow(pid=1, text="?", kind="confirm")):
        assert M.json_depth(json.loads(msg.encode())) <= 3


@pytest.mark.asyncio
async def test_session_answers_a_deep_message_with_bad_json_and_stays_up(harness: Harness):
    await harness.connect()
    harness.link.clear()
    harness.link.feed_text(json.dumps({"t": "ping", "x": nested(16)}))
    await settle(6)
    err = harness.link.last("error")
    assert err["code"] == "bad_json" and "16" in err["msg"]
    await harness.send({"t": "ping", "ts": 7})
    assert harness.link.last("pong") == {"t": "pong", "ts": 7}


# ------------------------------------------------ section 2: token length


def test_hello_session_token_is_bounded_at_the_message_layer():
    def hello(token: str) -> bytes:
        return json.dumps({"t": "hello", "proto": 1, "dev": "d1", "fw": "f", "session": token}).encode()

    assert M.decode(hello("x" * L.MAX_SESSION_TOKEN_CHARS)).session == "x" * 64
    for token in ("x" * 65, ""):
        with pytest.raises(M.ProtocolError) as exc:
            M.decode(hello(token))
        assert exc.value.code == "bad_field" and "session" in exc.value.msg
    assert M.decode(b'{"t":"hello","proto":1,"dev":"d1","fw":"f"}').session is None


def test_welcome_token_is_bounded_and_issued_tokens_fit():
    with pytest.raises(M.ProtocolError) as exc:
        M.Welcome(proto=1, brain="b", session="y" * 65).encode()
    assert exc.value.code == "bad_field"
    for _ in range(50):
        assert 1 <= len(Session._new_token()) <= L.MAX_SESSION_TOKEN_CHARS


@pytest.mark.asyncio
async def test_hello_with_an_overlong_token_is_refused_before_a_session_exists(harness: Harness):
    harness.link = FakeLink()
    import asyncio

    harness.task = asyncio.create_task(harness.registry.handle(harness.link))
    await settle()
    harness.link.feed_json(hello_dict("dev-1", session="t" * 65))
    await settle(8)
    err = harness.link.last("error")
    assert err["code"] == "bad_field" and "session" in err["msg"]
    assert harness.registry.sessions == {}
    assert harness.task.done()


def test_simulator_refuses_a_welcome_with_an_overlong_token(clock: FakeClock):
    out: list[Any] = []
    dev = DeviceModel(out.append, clock)
    dev.start()
    dev.handle({"t": "welcome", "proto": 1, "brain": "b", "session": "w" * 65})
    assert not dev.connected
    assert out[-1]["t"] == "error" and out[-1]["code"] == "bad_field"
    dev.handle({"t": "welcome", "proto": 1, "brain": "b", "session": "w" * 64})
    assert dev.connected and dev.session == "w" * 64


# ------------------------------------- section 7: toast vs pending popup


def test_simulator_drops_a_toasted_error_while_a_popup_is_pending(clock: FakeClock):
    out: list[Any] = []
    dev = DeviceModel(out.append, clock)
    dev.start()
    dev.handle({"t": "welcome", "proto": 1, "brain": "b", "session": "s-1"})
    dev.handle({"t": "screen.show", "sid": 3, "type": "text", "title": "T", "body": ""})
    dev.handle({"t": "popup.show", "pid": 5, "text": "Save?", "kind": "confirm"})
    dev.handle({"t": "error", "code": "app", "msg": "model down", "show": True})
    assert dev.popup is not None and dev.popup.pid == 5 and dev.popup.text == "Save?"
    assert dev.dropped_toasts == 1 and dev.errors_received[-1]["msg"] == "model down"
    out.clear()
    dev.press("select")                                       # the question still gets its answer
    assert out == [{"t": "ev.popup", "pid": 5, "result": "ok"}]
    dev.handle({"t": "error", "code": "app", "msg": "model down", "show": True})
    assert dev.popup is not None and dev.popup.pid == 0 and dev.popup.text == "model down"
    dev.handle({"t": "error", "code": "app", "msg": "again", "show": True})
    assert dev.popup.text == "again"                           # a toast may replace a toast
    dev.handle({"t": "error", "code": "too_big", "msg": "quiet"})
    assert dev.popup.text == "again" and len(dev.errors_received) == 4


# ------------------------------------ section 2: input modes from caps.input


@pytest.mark.asyncio
async def test_settings_app_skips_touch_on_a_device_without_a_touch_controller(harness: Harness):
    caps = {**DEFAULT_CAPS, "input": ["buttons", "ptt"]}
    await harness.connect(caps=caps)
    assert harness.session.device.available_input_modes == ["buttons", "both"]
    await harness.select_app("settings")
    await harness.select(2, "input_mode")                     # from both
    assert harness.link.last("settings.set") == {"t": "settings.set", "input_mode": "buttons"}
    await harness.send({"t": "ev.settings", "input_mode": "buttons"})
    await harness.select(2, "input_mode")                     # from buttons: never touch
    assert harness.link.last("settings.set") == {"t": "settings.set", "input_mode": "both"}


@pytest.mark.asyncio
async def test_settings_app_cycles_all_three_modes_when_touch_is_present(harness: Harness):
    await harness.connect()
    assert harness.session.device.available_input_modes == ["buttons", "touch", "both"]
    await harness.select_app("settings")
    seen = []
    for mode in ("buttons", "touch", "both"):
        await harness.select(2, "input_mode")
        seen.append(harness.link.last("settings.set")["input_mode"])
        await harness.send({"t": "ev.settings", "input_mode": mode})
    assert seen == ["buttons", "touch", "both"]


@pytest.mark.asyncio
async def test_settings_set_is_clamped_to_the_device_caps(harness: Harness):
    await harness.connect(caps={**DEFAULT_CAPS, "input": ["buttons", "ptt"]})
    harness.link.clear()
    await harness.session.set_device_settings(input_mode="touch", brightness=150, volume=-5)
    assert harness.link.last("settings.set") == {"t": "settings.set", "input_mode": "both",
                                                 "brightness": 100, "volume": 0}
    await harness.session.set_device_settings(input_mode="buttons", brightness=42)
    assert harness.link.last("settings.set") == {"t": "settings.set", "input_mode": "buttons", "brightness": 42}

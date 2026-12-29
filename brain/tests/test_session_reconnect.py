import asyncio

import pytest

from pocket_brain.clock import settle
from pocket_brain.protocol import audio as A
from pocket_brain.screens import Popup
from tests.conftest import Harness


@pytest.mark.asyncio
async def test_resume_reshows_screen_with_fresh_sid(harness: Harness):
    await harness.connect()
    await harness.select_app("echo")
    echo_sid = harness.sid()
    token = harness.link.last("welcome")["session"]
    await harness.disconnect()
    assert not harness.session.connected
    await harness.connect(session=token)
    welcome = harness.link.last("welcome")
    assert welcome["resumed"] is True and welcome["session"] == token
    types = [m["t"] for m in harness.link.sent_json()]
    assert types[:3] == ["welcome", "status.set", "screen.show"]
    show = harness.link.last("screen.show")
    assert show["type"] == "text" and show["title"] == "Echo" and show["sid"] != echo_sid
    assert [a.id for a in harness.session.apps] == ["launcher", "echo"]
    assert harness.link.last("status.set")["text"] == "Echo"


@pytest.mark.asyncio
async def test_link_loss_answers_an_open_question_with_back(harness: Harness):
    await harness.connect()
    session = harness.session
    task = asyncio.create_task(session.popup(Popup(text="Stop?", kind="confirm", ok="Yes", cancel="No")))
    await settle(4)
    assert harness.link.last("popup.show")["kind"] == "confirm"
    token = harness.link.last("welcome")["session"]
    await harness.disconnect()
    assert await asyncio.wait_for(task, 1) == "back"      # the question could not be answered
    assert session.pending_popup is None
    await harness.connect(session=token)
    assert harness.link.last("popup.show") is None         # an abandoned question is not re-shown


@pytest.mark.asyncio
async def test_link_loss_drops_a_pending_toast(harness: Harness):
    await harness.connect()
    session = harness.session
    await session.toast("Saved")
    token = harness.link.last("welcome")["session"]
    await harness.disconnect()
    await harness.connect(session=token)
    assert harness.link.last("popup.show") is None and session.pending_popup is None


@pytest.mark.asyncio
async def test_resume_resends_a_popup_raised_while_disconnected(harness: Harness):
    await harness.connect()
    token = harness.link.last("welcome")["session"]
    await harness.disconnect()
    session = harness.session
    task = asyncio.create_task(session.popup(Popup(text="Later?", kind="confirm", ok="Yes", cancel="No")))
    await settle(4)
    first_pid = session.pending_popup.pid
    assert harness.link.last("popup.show") is None         # nothing reaches the dead link
    await harness.connect(session=token)
    types = [m["t"] for m in harness.link.sent_json()]
    assert types[:4] == ["welcome", "status.set", "screen.show", "popup.show"]    # section 8 order
    shows = harness.link.of_type("popup.show")
    assert len(shows) == 1 and shows[0]["text"] == "Later?" and shows[0]["pid"] != first_pid
    await harness.send({"t": "ev.popup", "pid": shows[0]["pid"], "result": "ok"})
    assert await asyncio.wait_for(task, 1) == "ok"         # the answer to the new pid reaches the app
    assert session.pending_popup is None


@pytest.mark.asyncio
async def test_resume_skips_a_toast_whose_time_has_passed(harness: Harness, clock):
    await harness.connect()
    token = harness.link.last("welcome")["session"]
    await harness.disconnect()
    await harness.session.toast("Time's up", timeout_ms=1500)
    clock.advance(5_000)                                    # long gone by the time the device is back
    await harness.connect(session=token)
    assert harness.link.last("popup.show") is None and harness.session.pending_popup is None


@pytest.mark.asyncio
async def test_reconnect_without_token_starts_fresh(harness: Harness):
    await harness.connect()
    await harness.select_app("echo")
    await harness.disconnect()
    await harness.connect()
    assert harness.link.last("welcome")["resumed"] is False
    assert harness.link.last("screen.show")["title"] == "Apps"
    assert [a.id for a in harness.session.apps] == ["launcher"]


@pytest.mark.asyncio
async def test_link_loss_resets_speaker_and_capture(harness: Harness):
    await harness.connect()
    await harness.select_app("echo")
    sid = harness.sid()
    await harness.send({"t": "ev.ptt", "sid": sid, "state": "start", "stream": 1})
    assert harness.session.capture is not None and harness.session.capture.stream == 1
    pcm = b"\x01\x00" * 320
    for n in range(10):
        harness.link.feed_audio(A.pack_audio(A.FMT_PCM16, 1, n, pcm))
    await settle(6)
    await harness.send({"t": "ev.ptt", "sid": sid, "state": "stop", "stream": 1})
    assert harness.link.last("audio.play") is not None
    assert harness.session.speaker.playing
    await harness.disconnect()
    assert harness.session.capture is None
    assert not harness.session.speaker.playing


@pytest.mark.asyncio
async def test_session_expires_after_keep_time(harness: Harness, clock):
    await harness.connect()
    await harness.disconnect()
    assert "dev-1" in harness.registry.sessions
    clock.advance(600_000 + 1)
    await settle(8)
    assert "dev-1" not in harness.registry.sessions

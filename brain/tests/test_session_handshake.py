import asyncio

import pytest

from pocket_brain.clock import settle
from pocket_brain.protocol import limits as L
from tests.conftest import FakeLink, Harness, hello_dict


@pytest.mark.asyncio
async def test_hello_gets_welcome_status_and_launcher(harness: Harness):
    await harness.connect()
    types = [m["t"] for m in harness.link.sent_json()]
    assert types[:3] == ["welcome", "status.set", "screen.show"]
    welcome = harness.link.last("welcome")
    assert welcome["proto"] == L.PROTO_VERSION and welcome["resumed"] is False
    assert welcome["audio"]["mic"] == "pcm16" and welcome["audio"]["spk"] == "pcm16"
    # Section 6: the send-ahead follows the advertised play buffer (4 s on
    # the simulator and the firmware), a margin below it and capped.
    play_buf = hello_dict()["caps"]["play_buf_ms"]
    assert welcome["audio"]["ahead_ms"] == L.ahead_ms_for(play_buf) == min(L.MAX_AHEAD_MS, play_buf - L.AHEAD_MARGIN_MS)
    assert welcome["keepalive_s"] == 10 and isinstance(welcome["time"], int)
    show = harness.link.last("screen.show")
    assert show["type"] == "list" and show["title"] == "Apps"
    ids = [it["id"] for it in show["items"]]
    assert ids[:5] == ["chat", "notes", "pomodoro", "echo", "settings"]   # other tests register more apps
    assert harness.session.device.dev == "dev-1"


@pytest.mark.asyncio
async def test_audio_format_negotiation_prefers_pcm_then_adpcm(harness: Harness):
    caps = {"mic": ["adpcm"], "spk": ["adpcm", "pcm16"], "play_buf_ms": 1200}
    await harness.connect(caps={**hello_dict()["caps"], **caps})
    welcome = harness.link.last("welcome")
    assert welcome["audio"]["mic"] == "adpcm" and welcome["audio"]["spk"] == "pcm16"
    assert welcome["audio"]["ahead_ms"] == L.ahead_ms_for(1200) == max(L.MIN_AHEAD_MS, 1200 - L.AHEAD_MARGIN_MS)


@pytest.mark.asyncio
async def test_small_play_buffer_gets_a_small_send_ahead_and_the_setting_caps_it(harness: Harness, settings):
    await harness.connect(caps={**hello_dict()["caps"], "play_buf_ms": 2000})
    assert harness.link.last("welcome")["audio"]["ahead_ms"] == L.ahead_ms_for(2000) == 2000 - L.AHEAD_MARGIN_MS
    await harness.disconnect()
    settings.ahead_ms = 800                                   # AUDIO_AHEAD_MS only lowers the derived value
    await harness.connect(dev="dev-2", caps={**hello_dict()["caps"], "play_buf_ms": 4000})
    assert harness.link.last("welcome")["audio"]["ahead_ms"] == 800
    assert harness.registry.sessions["dev-2"].speaker.ahead_ms == 800


def test_ahead_ms_for_follows_the_buffer_within_its_bounds():
    assert L.ahead_ms_for(1000) == L.MIN_AHEAD_MS                 # never below the floor
    assert L.ahead_ms_for(2000) == 2000 - L.AHEAD_MARGIN_MS        # the protocol's fallback buffer
    assert L.ahead_ms_for(4000) == L.MAX_AHEAD_MS                  # the firmware's 4 s buffer hits the cap
    assert L.ahead_ms_for(4000, cap=1500) == 1500
    assert L.ahead_ms_for(4000, margin=L.BLE_AHEAD_MARGIN_MS) == min(L.MAX_AHEAD_MS, 4000 - L.BLE_AHEAD_MARGIN_MS)
    assert L.DEFAULT_AHEAD_MS == L.ahead_ms_for(L.DEFAULT_PLAY_BUF_MS)


@pytest.mark.asyncio
async def test_wrong_proto_gets_bye(registry, clock):
    link = FakeLink()
    task = asyncio.create_task(registry.handle(link))
    await settle()
    link.feed_json(hello_dict(proto=2))
    await settle(8)
    assert link.last("bye") == {"t": "bye", "reason": "proto", "supported": [1]}
    assert link.closed and task.done()


@pytest.mark.asyncio
async def test_auth_mismatch_gets_bye(registry, settings, clock):
    settings.auth_token = "secret"
    link = FakeLink()
    task = asyncio.create_task(registry.handle(link))
    await settle()
    link.feed_json(hello_dict(auth="wrong"))
    await settle(8)
    assert link.last("bye")["reason"] == "auth" and task.done()
    ok = FakeLink()
    task = asyncio.create_task(registry.handle(ok))
    await settle()
    ok.feed_json(hello_dict(auth="secret"))
    await settle(8)
    assert ok.last("welcome") is not None
    ok.disconnect()
    await settle(8)
    await registry.shutdown()


@pytest.mark.asyncio
async def test_first_message_must_be_hello(registry, clock):
    link = FakeLink()
    task = asyncio.create_task(registry.handle(link))
    await settle()
    link.feed_json({"t": "ev.key", "sid": 1, "key": "up"})
    await settle(8)
    assert link.last("error")["code"] == "proto" and task.done()


@pytest.mark.asyncio
async def test_hello_timeout_closes_the_link(registry, clock):
    link = FakeLink()
    task = asyncio.create_task(registry.handle(link))
    await settle()
    clock.advance(L.HELLO_TIMEOUT_S * 1000 + 1)
    await settle(8)
    assert task.done() and link.closed


@pytest.mark.asyncio
async def test_ping_is_answered_and_silence_closes(harness: Harness, clock):
    await harness.connect()
    await harness.send({"t": "ping", "ts": 123})
    assert harness.link.last("pong") == {"t": "pong", "ts": 123}
    # keepalive: three missed periods close the link
    clock.advance(10_000)
    await settle(6)
    assert not harness.link.closed
    clock.advance(25_000)
    await settle(6)
    assert harness.link.closed


@pytest.mark.asyncio
async def test_unknown_type_and_fields_are_tolerated(harness: Harness):
    await harness.connect()
    harness.link.clear()
    await harness.send({"t": "ev.future", "x": 1})
    await harness.send({"t": "ping", "ts": 1, "novel": True})
    assert harness.link.of_type("error") == []
    assert harness.link.last("pong") is not None


@pytest.mark.asyncio
async def test_bad_json_and_bad_fields_are_reported(harness: Harness):
    await harness.connect()
    harness.link.clear()
    harness.link.feed_text("{not json")
    await settle(6)
    assert harness.link.last("error")["code"] == "bad_json"
    await harness.send({"t": "ev.key", "sid": "x", "key": "up"})
    assert harness.link.last("error")["code"] == "bad_field"

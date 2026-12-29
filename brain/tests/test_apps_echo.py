import json

import pytest

from pocket_brain.clock import settle
from pocket_brain.protocol import audio as A
from pocket_brain.protocol import limits as L
from tests.conftest import Harness

FRAME = b"\x10\x00" * L.MIC_FRAME_SAMPLES   # 20 ms


@pytest.mark.asyncio
async def test_echo_records_ptt_and_plays_it_back(harness: Harness, clock):
    await harness.connect()
    await harness.select_app("echo")
    sid = harness.sid()
    harness.link.clear()
    await harness.send({"t": "ev.ptt", "sid": sid, "state": "start", "stream": 1})
    assert harness.link.last("text.footer")["footer"] == "Listening..."
    for n in range(50):                                     # one second
        harness.link.feed_audio(A.pack_audio(A.FMT_PCM16, 1, n, FRAME))
    await settle(6)
    await harness.send({"t": "ev.ptt", "sid": sid, "state": "stop", "stream": 1})
    # Echo plays back at the stop itself, so a frame that arrives in the
    # grace window behind it is routed by the session but not recorded
    # (Chat and Notes do feed such frames into the transcript tail).
    harness.link.feed_audio(A.pack_audio(A.FMT_PCM16, 1, 50, FRAME))
    await settle(6)
    assert harness.session.stats["dropped_audio"] == 0
    play = harness.link.last("audio.play")
    assert play is not None and play["fmt"] == "pcm16" and play["stream"] >= 128
    appended = "".join(m["text"] for m in harness.link.of_type("text.append"))
    assert "Recorded 1.0 s" in appended
    for _ in range(200):
        clock.advance(20)
        await settle(3)
        if harness.link.last("audio.end"):
            break
    assert harness.link.last("audio.end")["stream"] == play["stream"]
    sent_ms = sum(A.payload_duration_ms(*A.unpack_audio(d)[::1]) if False else
                  A.payload_duration_ms(A.unpack_audio(d)[0].fmt, A.unpack_audio(d)[1])
                  for d in harness.link.sent_audio())
    assert sent_ms == pytest.approx(1000, abs=1)
    await harness.send({"t": "ev.audio", "stream": play["stream"], "state": "done", "played_ms": 1000,
                        "buffered_ms": 0})
    assert harness.link.last("text.footer")["footer"] == "Hold to talk"


@pytest.mark.asyncio
async def test_new_ptt_during_playback_stops_it(harness: Harness, clock):
    await harness.connect()
    await harness.select_app("echo")
    sid = harness.sid()
    await harness.send({"t": "ev.ptt", "sid": sid, "state": "start", "stream": 2})
    for n in range(100):
        harness.link.feed_audio(A.pack_audio(A.FMT_PCM16, 2, n, FRAME))
    await settle(6)
    await harness.send({"t": "ev.ptt", "sid": sid, "state": "stop", "stream": 2})
    play = harness.link.last("audio.play")
    assert play is not None and harness.session.speaker.playing
    await harness.send({"t": "ev.ptt", "sid": sid, "state": "start", "stream": 3})
    assert harness.link.last("audio.stop")["stream"] == play["stream"]
    assert harness.session.capture is not None and harness.session.capture.stream == 3


@pytest.mark.asyncio
async def test_frames_of_other_streams_are_dropped(harness: Harness):
    await harness.connect()
    await harness.select_app("echo")
    harness.link.feed_audio(A.pack_audio(A.FMT_PCM16, 9, 0, FRAME))
    await settle(4)
    assert harness.session.stats["dropped_audio"] == 1
    harness.link.feed_audio(b"\x09")
    await settle(4)
    assert harness.link.last("error")["code"] == "bad_audio"


@pytest.mark.asyncio
async def test_frames_right_behind_ptt_start_are_not_lost(harness: Harness, clock):
    """A real link delivers the first mic frames in the same read batch as
    ev.ptt start; the app must still see them (ordering through its worker)."""
    await harness.connect()
    await harness.select_app("echo")
    sid = harness.sid()
    harness.link.clear()
    harness.link.feed_text(json.dumps({"t": "ev.ptt", "sid": sid, "state": "start", "stream": 1}))
    for n in range(25):
        harness.link.feed_audio(A.pack_audio(A.FMT_PCM16, 1, n, FRAME))
    harness.link.feed_text(json.dumps({"t": "ev.ptt", "sid": sid, "state": "stop", "stream": 1}))
    await settle(12)
    appended = "".join(m["text"] for m in harness.link.of_type("text.append"))
    assert "Recorded 0.5 s" in appended
    assert harness.link.last("audio.play") is not None

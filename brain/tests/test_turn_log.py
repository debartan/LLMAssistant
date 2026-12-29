"""One structured line per voice turn on logger ``pocket_brain.turns``."""

import logging
import re

import pytest

from pocket_brain.clock import settle
from pocket_brain.protocol import audio as A
from pocket_brain.protocol import limits as L
from tests.conftest import Harness

FRAME = b"\x10\x00" * L.MIC_FRAME_SAMPLES


async def advance(h: Harness, ms: int, step: int = 20) -> None:
    for _ in range(max(1, ms // step)):
        h.clock.advance(step)
        await settle(4)


async def spoken_turn(h: Harness, sid: int, stream: int) -> None:
    """A complete turn: utterance, reply spoken, device reports done."""
    await h.send({"t": "ev.ptt", "sid": sid, "state": "start", "stream": stream})
    for n in range(20):
        h.link.feed_audio(A.pack_audio(A.FMT_PCM16, stream, n, FRAME))
    await settle(8)
    await h.send({"t": "ev.ptt", "sid": sid, "state": "stop", "stream": stream})
    await advance(h, L.LATE_FRAME_GRACE_MS)
    await advance(h, 2000)                          # the fake speech plays out
    h.link.feed_json({"t": "ev.audio", "stream": h.link.last("audio.play")["stream"], "state": "done",
                      "played_ms": 400, "buffered_ms": 0})
    await settle(10)


def turn_lines(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "pocket_brain.turns"]


@pytest.mark.asyncio
async def test_turn_line_has_every_mark(vharness: Harness, settings, caplog):
    settings.turn_log = True
    h = vharness
    await h.connect()
    await h.select_app("chat")
    sid = h.sid()
    with caplog.at_level(logging.INFO, logger="pocket_brain.turns"):
        await spoken_turn(h, sid, stream=1)
    lines = turn_lines(caplog)
    assert len(lines) == 1, lines
    line = lines[0]
    assert line.startswith("turn dev=dev-1 n=1 outcome=ok ")
    for key in ("transcript_ms=", "first_delta_ms=", "first_audio_ms=", "done_ms=", "underruns=0", "chars="):
        assert key in line
    assert "=None" not in line and "=-" not in line


@pytest.mark.asyncio
async def test_interrupted_and_empty_turns_report_dashes_not_negative_times(vharness: Harness, settings, caplog):
    """An empty turn right after a spoken one used to report the previous
    stream's audio marks (as negative times); an interrupted turn reported
    None for the marks it never reached, or nothing at all when the
    interruption came during the tail transcription."""
    settings.turn_log = True
    h = vharness
    await h.connect()
    await h.select_app("chat")
    sid = h.sid()
    with caplog.at_level(logging.INFO, logger="pocket_brain.turns"):
        await spoken_turn(h, sid, stream=1)
        # turn 2: no frames at all -> "Didn't catch that"
        await h.send({"t": "ev.ptt", "sid": sid, "state": "start", "stream": 2})
        await h.send({"t": "ev.ptt", "sid": sid, "state": "stop", "stream": 2})
        await advance(h, L.LATE_FRAME_GRACE_MS)
        await settle(10)
        # turn 3: interrupted by a new push-to-talk while the reply is spoken
        plays_before = len(h.link.of_type("audio.play"))
        await h.send({"t": "ev.ptt", "sid": sid, "state": "start", "stream": 3})
        for n in range(20):
            h.link.feed_audio(A.pack_audio(A.FMT_PCM16, 3, n, FRAME))
        await settle(8)
        await h.send({"t": "ev.ptt", "sid": sid, "state": "stop", "stream": 3})
        await advance(h, L.LATE_FRAME_GRACE_MS)
        await advance(h, 200)
        assert len(h.link.of_type("audio.play")) == plays_before + 1      # speech has begun
        await h.send({"t": "ev.ptt", "sid": sid, "state": "start", "stream": 4})
        await settle(10)
        # turn 4: interrupted during the tail transcription (no transcript yet)
        for n in range(20):
            h.link.feed_audio(A.pack_audio(A.FMT_PCM16, 4, n, FRAME))
        await settle(8)
        await h.send({"t": "ev.ptt", "sid": sid, "state": "stop", "stream": 4})
        await settle(2)                                                   # inside the grace window
        await h.send({"t": "ev.ptt", "sid": sid, "state": "start", "stream": 5})
        await settle(10)
    lines = turn_lines(caplog)
    outcomes = [re.search(r"outcome=(\w+)", line).group(1) for line in lines]
    assert outcomes == ["ok", "empty", "interrupted", "interrupted"], lines
    for line in lines:
        assert "=None" not in line, line
        assert re.search(r"=-\d", line) is None, f"negative mark: {line}"
    assert "first_audio_ms=- done_ms=-" in lines[1]
    assert re.search(r"first_audio_ms=\d+ done_ms=-", lines[2]), lines[2]
    assert "transcript_ms=- first_delta_ms=- first_audio_ms=- done_ms=-" in lines[3]


@pytest.mark.asyncio
async def test_turn_log_is_silent_when_disabled(vharness: Harness, settings, caplog):
    settings.turn_log = False
    h = vharness
    await h.connect()
    await h.select_app("chat")
    sid = h.sid()
    with caplog.at_level(logging.INFO, logger="pocket_brain.turns"):
        await h.send({"t": "ev.ptt", "sid": sid, "state": "start", "stream": 1})
        for n in range(20):
            h.link.feed_audio(A.pack_audio(A.FMT_PCM16, 1, n, FRAME))
        await settle(8)
        await h.send({"t": "ev.ptt", "sid": sid, "state": "stop", "stream": 1})
        await advance(h, L.LATE_FRAME_GRACE_MS + 2000)
    assert not [r for r in caplog.records if r.name == "pocket_brain.turns"]

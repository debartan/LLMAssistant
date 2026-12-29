"""Notes app: brain-started capture, live lines, partial saves, summary,
viewing, recovery after a dropped link, auto-stop."""

import pytest

from pocket_brain.clock import settle
from pocket_brain.protocol import audio as A
from pocket_brain.protocol import limits as L
from pocket_brain.services import Services
from tests.conftest import FakeLLM, Harness

FRAME = b"\x10\x00" * L.MIC_FRAME_SAMPLES


async def open_notes(h: Harness) -> None:
    await h.connect()
    await h.select_app("notes")
    show = h.link.last("screen.show")
    assert show["type"] == "list" and show["title"] == "Notes"
    assert show["items"][0] == {"id": "__new__", "label": "+ New recording"}


async def start_recording(h: Harness) -> tuple[int, int]:
    await h.select_app("__new__")
    rec = h.link.last("screen.show")
    assert rec["type"] == "recording" and rec["state"] == "recording"
    mic = h.link.last("mic.start")
    assert mic is not None and mic["stream"] >= L.BRAIN_STREAM_MIN
    assert h.link.last("status.set")["busy"] is True
    return int(rec["sid"]), int(mic["stream"])


def feed(h: Harness, stream: int, first: int, count: int) -> None:
    for n in range(first, first + count):
        h.link.feed_audio(A.pack_audio(A.FMT_PCM16, stream, n, FRAME))


@pytest.mark.asyncio
async def test_record_summarise_view_and_list(vharness: Harness, voice_services: Services, fake_llm: FakeLLM):
    h = vharness
    await open_notes(h)
    sid, stream = await start_recording(h)
    feed(h, stream, 0, 20)
    await settle(8)
    assert h.link.last("rec.line") == {"t": "rec.line", "sid": sid, "text": "hello"}
    assert voice_services.notes.partial() is None
    h.clock.advance(5_000)                        # partial save period
    await settle(8)
    partial = voice_services.notes.partial()
    assert partial is not None and partial.lines == ["hello"]
    h.link.clear()
    await h.send({"t": "ev.key", "sid": sid, "key": "select"})     # stop
    assert h.link.last("mic.stop")["stream"] == stream
    assert h.link.last("rec.state")["state"] == "processing"
    h.clock.advance(L.LATE_FRAME_GRACE_MS)
    await settle(12)
    show = h.link.last("screen.show")
    assert show["type"] == "text" and show["title"] == "Weekly sync"
    assert "We discussed the roadmap." in show["body"] and "- Alice: send the deck" in show["body"]
    assert h.link.last("status.set")["busy"] is False
    assert voice_services.notes.partial() is None
    notes = voice_services.notes.list()
    assert len(notes) == 1 and notes[0].transcript == "hello\nworld"
    assert notes[0].action_items == ["Alice: send the deck", "Bob: book the room"]
    assert "hello\nworld" in fake_llm.json_calls[0]
    # long press shows the transcript; back returns to the note, back again to the list
    await h.key("long")
    show = h.link.last("screen.show")
    assert show["title"] == "Transcript" and show["body"] == "hello\nworld"
    await h.key("back")
    assert h.link.last("screen.show")["title"] == "Weekly sync"
    await h.key("back")
    show = h.link.last("screen.show")
    assert show["title"] == "Notes"
    assert [it["label"] for it in show["items"]][:2] == ["+ New recording", "Weekly sync"]
    assert show["items"][1]["value"] == notes[0].date.strftime("%m-%d")
    # opening the row shows it again
    await h.select_app(notes[0].id)
    assert h.link.last("screen.show")["title"] == "Weekly sync"


@pytest.mark.asyncio
async def test_back_while_recording_asks_before_stopping(vharness: Harness, voice_services: Services):
    h = vharness
    await open_notes(h)
    sid, stream = await start_recording(h)
    feed(h, stream, 0, 10)
    await settle(8)
    h.link.clear()
    await h.send({"t": "ev.key", "sid": sid, "key": "back"})
    popup = h.link.last("popup.show")
    assert popup["kind"] == "confirm" and popup["text"] == "Stop and save?"
    assert h.link.last("mic.stop") is None
    await h.send({"t": "ev.popup", "pid": popup["pid"], "result": "cancel"})
    assert h.link.last("mic.stop") is None            # still recording
    await h.send({"t": "ev.key", "sid": sid, "key": "back"})
    popup = h.link.last("popup.show")
    await h.send({"t": "ev.popup", "pid": popup["pid"], "result": "ok"})
    assert h.link.last("mic.stop")["stream"] == stream
    h.clock.advance(L.LATE_FRAME_GRACE_MS)
    await settle(12)
    assert h.link.last("screen.show")["title"] == "Weekly sync"
    assert len(voice_services.notes.list()) == 1


@pytest.mark.asyncio
async def test_link_loss_keeps_a_partial_and_offers_recovery(vharness: Harness, voice_services: Services,
                                                              fake_llm: FakeLLM):
    h = vharness
    await open_notes(h)
    sid, stream = await start_recording(h)
    feed(h, stream, 0, 10)
    await settle(8)
    h.clock.advance(3_000)                        # 3 s into the recording (under the 5 s partial period)
    await settle(4)
    token = h.session.token
    await h.disconnect()
    partial = voice_services.notes.partial()
    assert partial is not None and partial.lines == ["hello", "world"]
    await h.connect(session=token)
    assert h.link.last("welcome")["resumed"] is True
    show = h.link.last("screen.show")
    assert show["type"] == "recording" and show["state"] == "paused"    # no capture is running
    assert show["elapsed_ms"] == 3_000                                  # the timer does not restart from 0
    assert show["lines"] == ["hello", "world"]                          # the tail collected at link-down
    assert h.link.last("mic.start") is None                             # capture is not restarted on resume
    popup = h.link.last("popup.show")
    assert popup["text"] == "Recording interrupted. Save what we have?"
    await h.send({"t": "ev.popup", "pid": popup["pid"], "result": "ok"})
    await settle(12)
    show = h.link.last("screen.show")
    assert show["type"] == "text" and show["title"] == "Weekly sync"
    assert voice_services.notes.partial() is None
    assert voice_services.notes.list()[0].transcript == "hello\nworld"
    await h.key("back")
    show = h.link.last("screen.show")
    assert show["title"] == "Notes" and [it["id"] for it in show["items"]][0] == "__new__"


@pytest.mark.asyncio
async def test_discarding_the_partial_returns_to_the_list(vharness: Harness, voice_services: Services):
    h = vharness
    await open_notes(h)
    sid, stream = await start_recording(h)
    feed(h, stream, 0, 10)
    await settle(8)
    token = h.session.token
    await h.disconnect()
    await h.connect(session=token)
    popup = h.link.last("popup.show")
    await h.send({"t": "ev.popup", "pid": popup["pid"], "result": "cancel"})
    assert voice_services.notes.partial() is None
    assert h.link.last("screen.show")["title"] == "Notes"
    assert voice_services.notes.list() == []
    assert h.session.status.busy is False                 # no spinner left behind
    assert h.link.last("status.set")["busy"] is False


@pytest.mark.asyncio
async def test_recording_stops_by_itself_at_the_limit(vharness: Harness, voice_services: Services):
    voice_services.settings.notes_max_s = 2
    h = vharness
    await open_notes(h)
    sid, stream = await start_recording(h)
    feed(h, stream, 0, 10)
    await settle(8)
    h.link.clear()
    h.clock.advance(2000)
    await settle(12)
    assert h.link.last("popup.show")["text"] == "Recording limit reached"
    assert h.link.last("mic.stop")["stream"] == stream
    h.clock.advance(L.LATE_FRAME_GRACE_MS)
    await settle(12)
    assert h.link.last("screen.show")["title"] == "Weekly sync"


@pytest.mark.asyncio
async def test_empty_recording_skips_the_model(vharness: Harness, voice_services: Services, fake_llm: FakeLLM):
    h = vharness
    await open_notes(h)
    await start_recording(h)
    await h.key("select")
    h.clock.advance(L.LATE_FRAME_GRACE_MS)
    await settle(12)
    show = h.link.last("screen.show")
    assert show["title"] == "Empty recording"
    assert fake_llm.json_calls == []
    assert voice_services.notes.list()[0].transcript == ""

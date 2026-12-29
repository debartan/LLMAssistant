"""Regression tests for the review findings on the Notes app: per-recording
timers, a quick reconnect during the tail transcription, the microphone on
an app error, late frames, the scripted provider, popups while recording,
capture caps and long-titled lists."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime

import pytest

from pocket_brain.clock import FakeClock, settle
from pocket_brain.protocol import limits as L
from pocket_brain.services import Services
from pocket_brain.services.notes_store import Note, NotesStore
from pocket_brain.services.stt import ScriptedSTT
from pocket_brain.session import SessionRegistry
from pocket_sim.device_model import DEFAULT_CAPS
from tests.conftest import FakeLLM, FakeSTT, FakeSttStream, FakeTTS, Harness
from tests.test_apps_notes import feed, open_notes, start_recording


@pytest.mark.asyncio
async def test_auto_stop_belongs_to_its_own_recording(vharness: Harness, voice_services: Services):
    voice_services.settings.notes_max_s = 10
    h = vharness
    await open_notes(h)
    sid, stream1 = await start_recording(h)            # t = 0
    feed(h, stream1, 0, 10)
    await settle(8)
    h.clock.advance(2000)                              # t = 2: stop by hand
    await settle(4)
    await h.send({"t": "ev.key", "sid": sid, "key": "select"})
    h.clock.advance(L.LATE_FRAME_GRACE_MS)
    await settle(12)
    assert h.link.last("screen.show")["title"] == "Weekly sync"
    await h.key("back")
    h.clock.advance(3000 - L.LATE_FRAME_GRACE_MS)      # t = 5: start the second meeting
    await settle(4)
    sid2, stream2 = await start_recording(h)
    feed(h, stream2, 0, 10)
    await settle(8)
    h.link.clear()
    h.clock.advance(5000)                              # t = 10: the first recording's timer fires
    await settle(12)
    assert h.link.last("mic.stop") is None and h.link.last("popup.show") is None
    assert h.session.apps[-1].recording
    h.clock.advance(5000)                              # t = 15: the second recording's own limit
    await settle(12)
    assert h.link.last("popup.show")["text"] == "Recording limit reached"
    assert h.link.last("mic.stop")["stream"] == stream2


class GatedSttStream(FakeSttStream):
    """finish() waits for ``gate``: a slow whisper tail."""

    gate: asyncio.Event | None = None

    async def finish(self) -> str:
        if GatedSttStream.gate is not None:
            await GatedSttStream.gate.wait()
        return await super().finish()


class GatedSTT(FakeSTT):
    def open(self) -> GatedSttStream:
        stream = GatedSttStream(list(self.segments), self.tail, self.per)
        self.streams.append(stream)
        return stream


@pytest.mark.asyncio
async def test_quick_reconnect_during_the_tail_waits_then_recovers_everything(settings, clock: FakeClock, tmp_path,
                                                                               fake_llm: FakeLLM):
    GatedSttStream.gate = asyncio.Event()
    stt = GatedSTT()
    settings.notes_dir = str(tmp_path / "notes")
    settings.notes_partial_s = 30
    services = Services(settings=settings, stt=stt, tts=FakeTTS(), llm=fake_llm, clock=clock,
                        notes=NotesStore(settings.notes_dir))
    h = Harness(SessionRegistry(services, brain_name="test-brain", keep_s=600), clock)
    try:
        await open_notes(h)
        sid, stream = await start_recording(h)
        feed(h, stream, 0, 10)                           # one live segment, no partial saved yet (30 s period)
        await settle(8)
        token = h.session.token
        await h.disconnect()
        partial = services.notes.partial()
        assert partial is not None and partial.lines == ["hello"]      # saved before the first await
        await h.connect(session=token)                   # the device is back before the tail finished
        assert h.link.last("welcome")["resumed"] is True # the handshake is not held up by the tail
        assert h.link.last("screen.show")["state"] == "paused"
        assert h.link.last("popup.show") is None         # the question waits for the tail
        GatedSttStream.gate.set()
        await settle(12)
        popup = h.link.last("popup.show")
        assert popup["text"] == "Recording interrupted. Save what we have?"
        assert services.notes.partial().lines == ["hello", "world"]
        await h.send({"t": "ev.popup", "pid": popup["pid"], "result": "ok"})
        await settle(12)
        assert h.link.last("screen.show")["title"] == "Weekly sync"
        notes = services.notes.list()
        assert len(notes) == 1 and notes[0].transcript == "hello\nworld"
        assert services.notes.partial() is None
        assert h.session.status.busy is False
    finally:
        GatedSttStream.gate.set()
        await h.finish()


@pytest.mark.asyncio
async def test_app_error_while_recording_stops_the_mic(vharness: Harness, voice_services: Services, monkeypatch):
    h = vharness
    await open_notes(h)
    sid, stream = await start_recording(h)
    feed(h, stream, 0, 20)
    await settle(8)

    def boom(*a, **k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(voice_services.notes, "save_partial", boom)
    h.link.clear()
    h.clock.advance(5_000)                             # partial save period -> raises -> close_app
    await settle(12)
    types = [m["t"] for m in h.link.sent_json()]
    assert h.link.last("mic.stop") == {"t": "mic.stop", "stream": stream}
    assert types.index("mic.stop") < types.index("screen.show")   # the device stops capturing before the launcher shows
    assert h.link.last("screen.show")["title"] == "Apps"
    assert h.session.capture is None


@pytest.mark.asyncio
async def test_late_frames_after_stop_reach_the_tail(vharness: Harness, fake_stt: FakeSTT):
    h = vharness
    await open_notes(h)
    sid, stream = await start_recording(h)
    feed(h, stream, 0, 5)
    await settle(6)
    await h.send({"t": "ev.key", "sid": sid, "key": "select"})
    assert h.link.last("mic.stop")["stream"] == stream
    feed(h, stream, 5, 3)                              # in flight behind the stop
    await settle(6)
    assert fake_stt.streams[0].frames == 8 and h.session.stats["dropped_audio"] == 0
    h.clock.advance(L.LATE_FRAME_GRACE_MS)
    await settle(12)
    assert h.link.last("screen.show")["title"] == "Weekly sync"


@pytest.mark.asyncio
async def test_scripted_stt_transcript_reaches_the_note(settings, clock: FakeClock, tmp_path, fake_llm: FakeLLM):
    settings.notes_dir = str(tmp_path / "notes")
    services = Services(settings=settings, stt=ScriptedSTT("hello there", min_frames=1), tts=FakeTTS(),
                        llm=fake_llm, clock=clock, notes=NotesStore(settings.notes_dir))
    h = Harness(SessionRegistry(services, brain_name="test-brain", keep_s=600), clock)
    try:
        await open_notes(h)
        sid, stream = await start_recording(h)
        feed(h, stream, 0, 25)
        await settle(8)
        await h.send({"t": "ev.key", "sid": sid, "key": "select"})
        h.clock.advance(L.LATE_FRAME_GRACE_MS)
        await settle(12)
        assert h.link.last("screen.show")["title"] == "Weekly sync"
        assert services.notes.list()[0].transcript == "hello there"
        assert "hello there" in fake_llm.json_calls[0]
    finally:
        await h.finish()


@pytest.mark.asyncio
async def test_popup_while_recording_keeps_the_transcript_flowing(vharness: Harness, fake_stt: FakeSTT,
                                                                   voice_services: Services):
    h = vharness
    await open_notes(h)
    sid, stream = await start_recording(h)
    feed(h, stream, 0, 5)
    await settle(6)
    await h.send({"t": "ev.key", "sid": sid, "key": "back"})
    popup = h.link.last("popup.show")
    assert popup["text"] == "Stop and save?"
    h.link.clear()
    feed(h, stream, 5, 30)                             # the worker is parked on the popup
    await settle(10)
    assert fake_stt.streams[0].frames == 35            # frames were fed meanwhile
    assert h.link.last("rec.line")["text"] == "hello"  # and the live transcript kept updating
    assert h.session._workers[id(h.session.apps[-1])].queue.qsize() == 0   # nothing piled up behind the popup
    await h.send({"t": "ev.popup", "pid": popup["pid"], "result": "cancel"})
    assert h.session.apps[-1].recording
    await h.disconnect()
    assert voice_services.notes.partial().lines == ["hello", "world"]


@pytest.mark.asyncio
async def test_brain_capture_past_its_cap_drops_frames_but_still_stops_cleanly(vharness: Harness, fake_stt: FakeSTT):
    h = vharness
    await open_notes(h)
    sid, stream = await start_recording(h)
    cap = h.session.capture
    assert cap is not None and cap.max_bytes == 3600 * L.SAMPLE_RATE * L.BYTES_PER_SAMPLE
    cap.max_bytes = 5 * L.MIC_FRAME_SAMPLES * L.BYTES_PER_SAMPLE
    feed(h, stream, 0, 8)
    await settle(8)
    assert h.session.stats["dropped_audio"] == 3 and fake_stt.streams[0].frames == 5
    await h.send({"t": "ev.key", "sid": sid, "key": "select"})
    assert h.link.last("mic.stop")["stream"] == stream
    h.clock.advance(L.LATE_FRAME_GRACE_MS)
    await settle(12)
    assert h.link.last("screen.show")["title"] == "Weekly sync"


@pytest.mark.asyncio
async def test_notes_list_with_long_titles_fits_a_small_max_msg(vharness: Harness, voice_services: Services):
    store = voice_services.notes
    for i in range(20):
        store.save(Note.new(datetime(2026, 12, 1, 9, i), 60, "Discussion about quarterly budget planning",
                            "summary", [], "transcript"))
    h = vharness
    await h.connect(caps={**DEFAULT_CAPS, "max_msg": 512})
    await h.select_app("notes")
    show = h.link.last("screen.show")
    assert show["title"] == "Notes" and show["items"][0]["id"] == "__new__"
    assert h.session.top_app.id == "notes"
    assert all("wrong" not in p["text"] for p in h.link.of_type("popup.show"))
    sizes = [len(json.dumps(m, separators=(",", ":")).encode("utf-8")) for m in h.link.sent_json()]
    assert max(sizes) <= 512
    # every note is reachable through More...
    seen = set()
    rows = show["items"]
    while rows and rows[-1]["id"] == "__more__":
        seen.update(r["id"] for r in rows if not r["id"].startswith("__"))
        await h.send({"t": "ev.select", "sid": show["sid"], "idx": len(rows) - 1, "id": "__more__"})
        rows = h.link.last("list.items")["items"]
    seen.update(r["id"] for r in rows if not r["id"].startswith("__"))
    assert len(seen) == 20
    sizes = [len(json.dumps(m, separators=(",", ":")).encode("utf-8")) for m in h.link.sent_json()]
    assert max(sizes) <= 512

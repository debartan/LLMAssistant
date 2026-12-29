"""Regression tests for the review findings on the Chat app: idle state
after a dropped link or a cancelled turn, late frames in the grace window,
a missing model, a push-to-talk during the tail transcription, model
errors."""

from __future__ import annotations

import asyncio
import threading
from typing import Any, AsyncIterator

import numpy as np
import pytest

from pocket_brain.clock import FakeClock, settle
from pocket_brain.protocol import audio as A
from pocket_brain.protocol import limits as L
from pocket_brain.services import Services
from pocket_brain.services.llm import NullLLM
from pocket_brain.services.notes_store import NotesStore
from pocket_brain.services.stt import NullSTT, Segmenter, WhisperSTT
from pocket_brain.services.tts import NullTTS
from pocket_brain.session import SessionRegistry
from tests.conftest import FakeConversation, FakeLLM, FakeSTT, FakeTTS, Harness
from tests.test_apps_chat import FRAME, advance, open_chat, speak


@pytest.mark.asyncio
async def test_link_loss_mid_reply_resumes_idle(vharness: Harness, fake_llm: FakeLLM):
    h = vharness
    sid = await open_chat(h)
    token = h.link.last("welcome")["session"]
    fake_llm.hold_after = 3                      # the model stalls after "Hello there. How"
    fake_llm.release.clear()
    await speak(h, sid)
    await settle(40)
    assert fake_llm.held.is_set() and h.link.last("text.footer")["footer"] == "Thinking..."
    await h.disconnect()
    app = h.session.apps[-1]
    assert app._idle and not h.session.status.busy and h.session.live_tasks == 0
    await h.connect(session=token)
    assert h.link.last("welcome")["resumed"] is True
    assert h.link.last("status.set") == {"t": "status.set", "text": "Chat", "busy": False}
    show = h.link.last("screen.show")
    assert show["footer"] == "Hold to talk" and show["body"].startswith("> hello world")
    assert fake_llm.conversations[0].history[-1] == {"role": "assistant", "content": "Hello there. How [interrupted]"}


@pytest.mark.asyncio
async def test_link_loss_while_ptt_held_resumes_idle(vharness: Harness):
    h = vharness
    sid = await open_chat(h)
    token = h.link.last("welcome")["session"]
    await h.send({"t": "ev.ptt", "sid": sid, "state": "start", "stream": 1})
    assert h.link.last("text.footer")["footer"] == "Listening..."
    await h.disconnect()
    await h.connect(session=token)
    assert h.link.last("status.set")["busy"] is False
    assert h.link.last("screen.show")["footer"] == "Hold to talk"


@pytest.mark.asyncio
async def test_long_press_then_no_during_a_reply_restores_the_footer(vharness: Harness, fake_llm: FakeLLM):
    h = vharness
    sid = await open_chat(h)
    fake_llm.hold_after = 3
    fake_llm.release.clear()
    await speak(h, sid)
    await settle(40)
    assert h.link.last("text.footer")["footer"] == "Thinking..."
    h.link.clear()
    await h.send({"t": "ev.key", "sid": sid, "key": "long"})
    popup = h.link.last("popup.show")
    assert popup["text"] == "New conversation?"
    await h.send({"t": "ev.popup", "pid": popup["pid"], "result": "cancel"})
    assert h.link.last("text.footer")["footer"] == "Hold to talk"
    assert h.link.last("status.set")["busy"] is False
    assert h.session.apps[-1]._idle


@pytest.mark.asyncio
async def test_late_frames_in_the_grace_window_reach_the_transcript(vharness: Harness, fake_stt: FakeSTT):
    h = vharness
    sid = await open_chat(h)
    await h.send({"t": "ev.ptt", "sid": sid, "state": "start", "stream": 1})
    for n in range(5):
        h.link.feed_audio(A.pack_audio(A.FMT_PCM16, 1, n, FRAME))
    await settle(6)
    await h.send({"t": "ev.ptt", "sid": sid, "state": "stop", "stream": 1})
    for n in range(5, 8):                        # in flight behind the stop
        h.link.feed_audio(A.pack_audio(A.FMT_PCM16, 1, n, FRAME))
    await settle(6)
    assert fake_stt.streams[0].frames == 8 and h.session.stats["dropped_audio"] == 0
    await advance(h, L.LATE_FRAME_GRACE_MS)
    assert h.link.last("text.body")["body"] == "> world\n\n"     # the tail was transcribed after the late frames
    h.clock.advance(L.LATE_FRAME_GRACE_MS + 1)
    h.link.feed_audio(A.pack_audio(A.FMT_PCM16, 1, 8, FRAME))    # too late: dropped by the session
    await settle(4)
    assert fake_stt.streams[0].frames == 8 and h.session.stats["dropped_audio"] == 1


@pytest.mark.asyncio
async def test_chat_without_a_model_explains_and_returns_to_launcher(settings, clock, caplog):
    services = Services(settings=settings, stt=NullSTT(), tts=NullTTS(), llm=NullLLM(), clock=clock)
    h = Harness(SessionRegistry(services, brain_name="test-brain", keep_s=600), clock)
    await h.connect()
    await h.select_app("chat")
    await settle(10)
    toast = h.link.last("popup.show")
    assert toast["kind"] == "toast" and "model" in toast["text"].lower()
    assert h.link.last("screen.show")["title"] == "Apps"
    assert [a.id for a in h.session.apps] == ["launcher"]
    assert h.session.live_tasks == 0
    assert not [r for r in caplog.records if r.levelname == "ERROR"]
    await h.finish()


def _loud(n: int) -> bytes:
    t = (np.arange(L.MIC_FRAME_SAMPLES) + n * L.MIC_FRAME_SAMPLES) / L.SAMPLE_RATE
    return (np.sin(2 * np.pi * 440.0 * t) * 0.3 * 32767).astype("<i2").tobytes()


SILENT = b"\x00\x00" * L.MIC_FRAME_SAMPLES


@pytest.mark.asyncio
async def test_new_ptt_during_the_tail_transcription_cancels_the_old_turn(settings, clock: FakeClock, tmp_path,
                                                                            fake_llm: FakeLLM):
    """The closed segment is still being transcribed (a slow whisper) when
    the user re-presses: the old turn must end, not answer later."""
    release = threading.Event()
    calls: list[int] = []

    def fn(pcm: bytes) -> str:
        calls.append(len(pcm))
        if len(pcm) > 30_000:                    # the long segment: slow
            release.wait(5.0)
            return "slow segment"
        return "tail"

    stt = WhisperSTT(fn, segmenter_factory=lambda: Segmenter(silence_ms=500, min_speech_ms=1000, preroll_ms=0))
    services = Services(settings=settings, stt=stt, tts=FakeTTS(), llm=fake_llm, clock=clock,
                        notes=NotesStore(tmp_path / "notes"))
    h = Harness(SessionRegistry(services, brain_name="test-brain", keep_s=600), clock)
    try:
        sid = await open_chat(h)
        await h.send({"t": "ev.ptt", "sid": sid, "state": "start", "stream": 1})
        frames = [_loud(i) for i in range(60)] + [SILENT] * 25 + [_loud(i) for i in range(20)]
        for n, pcm in enumerate(frames):
            h.link.feed_audio(A.pack_audio(A.FMT_PCM16, 1, n, pcm))
        await settle(10)
        await h.send({"t": "ev.ptt", "sid": sid, "state": "stop", "stream": 1})
        await advance(h, L.LATE_FRAME_GRACE_MS)
        for _ in range(100):                     # the tail finishes in its own thread; the segment blocks
            await asyncio.sleep(0.01)
            if "tail" in [c for c in ()]:
                break
            if len(calls) >= 2:
                break
        await asyncio.sleep(0.05)
        app = h.session.apps[-1]
        assert app.turn is not None and not app.turn.done()      # waiting for the slow segment
        assert h.link.last("text.footer")["footer"] == "Listening..."
        h.link.clear()
        await h.send({"t": "ev.ptt", "sid": sid, "state": "start", "stream": 2}, rounds=12)
        await settle(12)
        assert h.link.last("text.footer")["footer"] == "Listening..."
        assert app.recording and app.stream == 2
        assert app.turn is None or app.turn.done()
        assert fake_llm.conversations[0].history == []           # the old utterance was never answered
        assert h.link.of_type("audio.play") == []
    finally:
        release.set()
        await h.finish()


class FailingLLM(FakeLLM):
    def conversation(self, system: str) -> FakeConversation:
        conv = FailingConversation(self, system)
        self.conversations.append(conv)
        return conv


class FailingConversation(FakeConversation):
    async def ask(self, user_text: str) -> AsyncIterator[str]:
        self.history.append({"role": "user", "content": user_text})
        await asyncio.sleep(0)
        raise RuntimeError("rate limited")
        yield ""  # pragma: no cover


@pytest.mark.asyncio
async def test_model_error_toasts_and_restores_the_footer(settings, clock: FakeClock, tmp_path):
    settings.turn_log = False
    llm = FailingLLM()
    services = Services(settings=settings, stt=FakeSTT(), tts=FakeTTS(), llm=llm, clock=clock,
                        notes=NotesStore(tmp_path / "notes"))
    h = Harness(SessionRegistry(services, brain_name="test-brain", keep_s=600), clock)
    try:
        sid = await open_chat(h)
        await speak(h, sid)
        await settle(20)
        toast = h.link.last("popup.show")
        assert toast["kind"] == "toast" and toast["text"].startswith("Model error:")
        assert h.link.last("text.footer")["footer"] == "Hold to talk"
        assert h.link.last("status.set")["busy"] is False
        assert h.session.apps[-1]._idle
    finally:
        await h.finish()

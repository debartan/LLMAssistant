"""Chat app: the wire sequence of a voice turn, interruption, new
conversation, input-mode footer."""

import pytest

from pocket_brain.clock import settle
from pocket_brain.protocol import audio as A
from pocket_brain.protocol import limits as L
from tests.conftest import FakeLLM, FakeTTS, Harness

FRAME = b"\x10\x00" * L.MIC_FRAME_SAMPLES   # 20 ms


async def advance(h: Harness, ms: int, step: int = 20) -> None:
    for _ in range(max(1, ms // step)):
        h.clock.advance(step)
        await settle(4)


async def open_chat(h: Harness) -> int:
    await h.connect()
    await h.select_app("chat")
    show = h.link.last("screen.show")
    assert show["type"] == "text" and show["ptt"] == "hold" and show["footer"] == "Hold to talk"
    assert h.link.last("status.set")["text"] == "Chat"
    return int(show["sid"])


async def speak(h: Harness, sid: int, frames: int = 20, stream: int = 1) -> None:
    await h.send({"t": "ev.ptt", "sid": sid, "state": "start", "stream": stream})
    for n in range(frames):
        h.link.feed_audio(A.pack_audio(A.FMT_PCM16, stream, n, FRAME))
    await settle(8)
    await h.send({"t": "ev.ptt", "sid": sid, "state": "stop", "stream": stream})
    await advance(h, L.LATE_FRAME_GRACE_MS)          # grace window, then the tail is transcribed


def appended_after(h: Harness, t: str) -> str:
    msgs = h.link.sent_json()
    idx = max(i for i, m in enumerate(msgs) if m.get("t") == t)
    return "".join(m["text"] for m in msgs[idx + 1:] if m.get("t") == "text.append")


@pytest.mark.asyncio
async def test_voice_turn_streams_text_and_speech(vharness: Harness, fake_llm: FakeLLM, fake_tts: FakeTTS):
    h = vharness
    sid = await open_chat(h)
    h.link.clear()
    await h.send({"t": "ev.ptt", "sid": sid, "state": "start", "stream": 1})
    assert h.link.last("text.footer")["footer"] == "Listening..."
    assert h.link.last("status.set")["busy"] is True
    assert h.link.last("text.append")["text"] == "> "
    for n in range(20):
        h.link.feed_audio(A.pack_audio(A.FMT_PCM16, 1, n, FRAME))
    await settle(8)
    assert h.link.last("text.append")["text"] == "hello "      # live segment while holding
    await h.send({"t": "ev.ptt", "sid": sid, "state": "stop", "stream": 1})
    assert h.link.last("text.body") is None                     # tail waits for the grace window
    await advance(h, L.LATE_FRAME_GRACE_MS)
    assert h.link.last("text.body")["body"] == "> hello world\n\n"
    assert h.link.last("text.footer")["footer"] == "Thinking..."
    await settle(40)
    assert appended_after(h, "text.body") == "Hello there. How are you today?"
    play = h.link.last("audio.play")
    assert play is not None and play["stream"] >= L.BRAIN_STREAM_MIN
    assert fake_tts.calls == ["Hello there.", "How are you today?"]
    await advance(h, 1000)
    assert h.link.last("audio.end")["stream"] == play["stream"]
    await h.send({"t": "ev.audio", "stream": play["stream"], "state": "done", "played_ms": 400, "buffered_ms": 0})
    assert h.link.last("text.footer")["footer"] == "Hold to talk"
    assert h.link.last("status.set")["busy"] is False
    assert fake_llm.conversations[0].history == [
        {"role": "user", "content": "hello world"},
        {"role": "assistant", "content": "Hello there. How are you today?"},
    ]


@pytest.mark.asyncio
async def test_new_ptt_interrupts_the_reply_and_keeps_the_partial(vharness: Harness, fake_llm: FakeLLM):
    h = vharness
    sid = await open_chat(h)
    fake_llm.hold_after = 3                      # the model stalls after "Hello there. How"
    fake_llm.release.clear()
    await speak(h, sid)
    await settle(40)
    assert fake_llm.held.is_set()
    play = h.link.last("audio.play")
    assert play is not None                      # the first sentence is already being spoken
    h.link.clear()
    await h.send({"t": "ev.ptt", "sid": sid, "state": "start", "stream": 2})
    await settle(8)
    assert h.link.of_type("audio.stop") == [{"t": "audio.stop", "stream": play["stream"]}]
    assert h.link.last("text.footer")["footer"] == "Listening..."
    assert fake_llm.conversations[0].interrupts == 1    # the app told the model, not just the generator
    assert fake_llm.conversations[0].history[-1] == {"role": "assistant", "content": "Hello there. How [interrupted]"}
    # nothing said this time: the turn is dropped and the screen keeps the partial reply
    await h.send({"t": "ev.ptt", "sid": sid, "state": "stop", "stream": 2})
    await advance(h, L.LATE_FRAME_GRACE_MS)
    assert h.link.last("popup.show")["text"] == "Didn't catch that"
    assert h.link.last("text.body")["body"] == "> hello world\n\nHello there. How"
    assert h.link.last("text.footer")["footer"] == "Hold to talk"
    assert h.link.last("status.set")["busy"] is False


@pytest.mark.asyncio
async def test_select_during_reply_mutes_speech_but_text_continues(vharness: Harness, fake_llm: FakeLLM):
    h = vharness
    sid = await open_chat(h)
    fake_llm.hold_after = 3
    fake_llm.release.clear()
    await speak(h, sid)
    await settle(40)
    play = h.link.last("audio.play")
    assert play is not None
    h.link.clear()
    await h.send({"t": "ev.key", "sid": sid, "key": "select"})
    assert h.link.of_type("audio.stop") == [{"t": "audio.stop", "stream": play["stream"]}]
    fake_llm.release.set()
    await settle(40)
    assert "".join(m["text"] for m in h.link.of_type("text.append")).endswith("are you today?")
    assert h.link.of_type("audio.play") == []
    assert h.link.last("text.footer")["footer"] == "Hold to talk"
    assert fake_llm.conversations[0].history[-1]["content"] == "Hello there. How are you today?"


@pytest.mark.asyncio
async def test_long_press_starts_a_new_conversation(vharness: Harness, fake_llm: FakeLLM):
    h = vharness
    sid = await open_chat(h)
    await speak(h, sid)
    await settle(40)
    await advance(h, 1000)
    play = h.link.last("audio.play")
    await h.send({"t": "ev.audio", "stream": play["stream"], "state": "done", "played_ms": 400, "buffered_ms": 0})
    assert len(fake_llm.conversations[0].history) == 2
    h.link.clear()
    await h.send({"t": "ev.key", "sid": sid, "key": "long"})
    popup = h.link.last("popup.show")
    assert popup["kind"] == "confirm" and popup["text"] == "New conversation?"
    await h.send({"t": "ev.popup", "pid": popup["pid"], "result": "ok"})
    assert h.link.last("text.body")["body"] == ""
    assert fake_llm.conversations[0].history == []
    assert h.link.last("popup.show")["text"] == "New conversation"
    # declining keeps everything
    await h.send({"t": "ev.key", "sid": sid, "key": "long"})
    popup = h.link.last("popup.show")
    await h.send({"t": "ev.popup", "pid": popup["pid"], "result": "cancel"})
    assert h.link.last("popup.show")["pid"] == popup["pid"]


@pytest.mark.asyncio
async def test_footer_follows_the_input_mode(vharness: Harness):
    h = vharness
    await open_chat(h)
    await h.send({"t": "ev.settings", "input_mode": "touch"})
    assert h.link.last("text.footer")["footer"] == "Tap to talk"
    await h.send({"t": "ev.settings", "input_mode": "buttons"})
    assert h.link.last("text.footer")["footer"] == "Hold to talk"

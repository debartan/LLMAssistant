"""Regression tests for the review findings on the services and the
transports: cancellation through the speech tail, model adapters marking
interrupted replies and surfacing stream errors, the Agent SDK draining an
abandoned turn, the resampler at ratios above 2:1, piper failing loudly,
one BLE framing error per rejected message, stale speaker reports, the
simulator's device model, and the WebSocket origin and close bounds."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import threading
import types
from typing import Any, AsyncIterator

import numpy as np
import pytest
import websockets

from pocket_brain.audio_out import Speaker
from pocket_brain.clock import FakeClock
from pocket_brain.protocol import ble as B
from pocket_brain.protocol import limits as L
from pocket_brain.services import llm as llm_mod
from pocket_brain.services.llm import INTERRUPTED_MARK, AgentSdkLLM, OpenAICompatLLM
from pocket_brain.services.stt import Segmenter, WhisperStream
from pocket_brain.services.tts import PiperTTS, Resampler
from pocket_brain.transport.ble_framing import Reassembler, fragment
from pocket_brain.transport.websocket import WebSocketLink, WebSocketServer, connect
from pocket_sim.device_model import DeviceModel
from tests.conftest import FakeTTS
from tests.test_services_llm import _Handler, fake_openai_server  # noqa: F401  (fixture)
from tests.test_services_stt import SILENT, loud_frame
from tests.test_services_tts import FakeProcess, FakeStdin, FakeStdout, sine
from tests.test_sim_device_model import LIST, TEXT
from tests.test_sim_device_model import Harness as DeviceHarness
from tests.test_speaker import make, run, sentences


# ------------------------------------------------------------------- stt

@pytest.mark.asyncio
async def test_whisper_finish_propagates_the_callers_cancel():
    release = threading.Event()
    calls: list[int] = []

    def fn(pcm: bytes) -> str:
        calls.append(len(pcm))
        if len(pcm) > 30_000:
            release.wait(5.0)
            return "slow"
        return "tail"

    stream = WhisperStream(fn, Segmenter(silence_ms=500, min_speech_ms=1000, preroll_ms=0))
    try:
        for i in range(60):
            stream.feed(loud_frame(n=i))
        for _ in range(25):
            stream.feed(SILENT)                   # closes the long segment: the worker blocks in fn
        for i in range(20):
            stream.feed(loud_frame(n=i))          # the tail
        task = asyncio.create_task(stream.finish())
        for _ in range(200):
            await asyncio.sleep(0.01)
            if len(calls) >= 2:                   # the tail call happened; finish now awaits the worker
                break
        await asyncio.sleep(0.02)
        assert not task.done()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert task.cancelled()                    # not "returned normally after cancel()"
    finally:
        release.set()
    await asyncio.sleep(0.05)


# ------------------------------------------------------------------- llm

class _FakeResponse:
    def __init__(self, lines: list[str], stall: asyncio.Event | None) -> None:
        self.lines = lines
        self.stall = stall
        self.closed = False

    def raise_for_status(self) -> None:
        return None

    async def aiter_lines(self) -> AsyncIterator[str]:
        for line in self.lines:
            yield line
            await asyncio.sleep(0)
        if self.stall is not None:
            await self.stall.wait()

    async def aclose(self) -> None:
        self.closed = True


class _FakeHttpClient:
    def __init__(self, lines: list[str], stall: asyncio.Event | None = None) -> None:
        self.lines, self.stall = lines, stall
        self.responses: list[_FakeResponse] = []

    @contextlib.asynccontextmanager
    async def stream(self, method: str, url: str, **kw: Any):
        resp = _FakeResponse(self.lines, self.stall)
        self.responses.append(resp)
        yield resp

    async def aclose(self) -> None:
        return None


def _sse(words: list[str]) -> list[str]:
    return [f"data: {json.dumps({'choices': [{'delta': {'content': w}}]})}" for w in words]


async def _consume_until_cancelled(conv: Any, agen: Any, got: list[str]) -> None:
    try:
        async for delta in agen:
            got.append(delta)
    except asyncio.CancelledError:                # what ChatApp._answer does
        await conv.interrupt()
        with contextlib.suppress(Exception):
            await agen.aclose()
        raise


@pytest.mark.asyncio
async def test_openai_compat_cancel_mid_stream_marks_the_reply_interrupted():
    stall = asyncio.Event()
    client = _FakeHttpClient(_sse(["Hello", " there.", " How"]), stall)
    llm = OpenAICompatLLM("http://fake", "m", client=client)
    conv = llm.conversation("sys")
    got: list[str] = []
    agen = conv.ask("question")
    task = asyncio.create_task(_consume_until_cancelled(conv, agen, got))
    for _ in range(50):
        await asyncio.sleep(0)
        if len(got) == 3:
            break
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert conv.history[-1] == {"role": "assistant", "content": "Hello there. How" + INTERRUPTED_MARK}


@pytest.mark.asyncio
async def test_openai_compat_stream_error_chunk_raises(fake_openai_server):  # noqa: F811
    _Handler.stream_error = {"message": "rate limited", "type": "rate_limit_error"}
    try:
        llm = OpenAICompatLLM(fake_openai_server, "m")
        conv = llm.conversation("sys")
        with pytest.raises(RuntimeError, match="rate limited"):
            async for _ in conv.ask("hi"):
                pass
        assert conv.history == []
        _Handler.stream_error = "boom"                        # the Ollama string form
        conv = llm.conversation("sys")
        with pytest.raises(RuntimeError, match="boom"):
            async for _ in conv.ask("hi"):
                pass
        await llm.close()
    finally:
        _Handler.stream_error = None


def make_queue_sdk_stub(replies: dict[str, list[str]], *, hold_after: int | None = None,
                        hold: asyncio.Event | None = None, no_result_for: str | None = None) -> types.SimpleNamespace:
    """A ClaudeSDKClient stub with one message stream per client, as the
    real SDK has: an unread turn stays in the stream for the next reader."""

    class TextBlock:
        def __init__(self, text: str) -> None:
            self.text = text

    class AssistantMessage:
        def __init__(self, content: list[Any]) -> None:
            self.content = content

    class StreamEvent:
        def __init__(self, event: dict[str, Any]) -> None:
            self.event = event

    class ResultMessage:
        def __init__(self, result: str = "", structured_output: Any = None, is_error: bool = False) -> None:
            self.result, self.structured_output, self.is_error = result, structured_output, is_error

    class ClaudeAgentOptions:
        def __init__(self, **kw: Any) -> None:
            self.__dict__.update(kw)

    class ClaudeSDKClient:
        instances: list["ClaudeSDKClient"] = []

        def __init__(self, options: Any) -> None:
            self.options = options
            self.connected = False
            self.queries: list[str] = []
            self.interrupted = False
            self.stream: asyncio.Queue[Any] = asyncio.Queue()
            ClaudeSDKClient.instances.append(self)

        async def connect(self) -> None:
            self.connected = True

        async def disconnect(self) -> None:
            self.connected = False

        async def query(self, text: str) -> None:
            self.queries.append(text)
            deltas = replies[text]
            for i, d in enumerate(deltas):
                if hold is not None and hold_after is not None and i == hold_after and len(self.queries) == 1:
                    self.stream.put_nowait(("hold", None))
                self.stream.put_nowait(StreamEvent({"type": "content_block_delta",
                                                    "delta": {"type": "text_delta", "text": d}}))
            self.stream.put_nowait(AssistantMessage([TextBlock("".join(deltas))]))
            if text != no_result_for:
                self.stream.put_nowait(ResultMessage(result="".join(deltas)))

        async def interrupt(self) -> None:
            self.interrupted = True

        async def receive_response(self) -> AsyncIterator[Any]:
            while True:
                item = await self.stream.get()
                if isinstance(item, tuple) and item[0] == "hold":
                    assert hold is not None
                    await hold.wait()
                    continue
                yield item
                if isinstance(item, ResultMessage):
                    return

    return types.SimpleNamespace(TextBlock=TextBlock, AssistantMessage=AssistantMessage, StreamEvent=StreamEvent,
                                 ResultMessage=ResultMessage, ClaudeAgentOptions=ClaudeAgentOptions,
                                 ClaudeSDKClient=ClaudeSDKClient)


@pytest.mark.asyncio
async def test_agent_sdk_drains_an_interrupted_turn_before_the_next_query():
    hold = asyncio.Event()
    sdk = make_queue_sdk_stub({"first": ["One", " two", " three", " four"], "second": ["Alpha", " beta"]},
                              hold_after=2, hold=hold)
    conv = AgentSdkLLM("m", sdk=sdk).conversation("sys")
    got: list[str] = []
    agen = conv.ask("first")
    task = asyncio.create_task(_consume_until_cancelled(conv, agen, got))
    for _ in range(50):
        await asyncio.sleep(0)
        if len(got) == 2:
            break
    task.cancel()                                            # a new push-to-talk
    with pytest.raises(asyncio.CancelledError):
        await task
    assert conv.history[-1] == {"role": "assistant", "content": "One two" + INTERRUPTED_MARK}
    client = sdk.ClaudeSDKClient.instances[0]
    assert client.interrupted
    hold.set()
    assert [d async for d in conv.ask("second")] == ["Alpha", " beta"]   # not the stale " three four"
    assert client.queries == ["first", "second"]
    assert len(sdk.ClaudeSDKClient.instances) == 1          # the session was kept
    assert conv.history[-1] == {"role": "assistant", "content": "Alpha beta"}


@pytest.mark.asyncio
async def test_agent_sdk_restarts_the_session_when_the_drain_times_out(monkeypatch):
    monkeypatch.setattr(llm_mod, "DRAIN_TIMEOUT_S", 0.05)
    hold = asyncio.Event()
    sdk = make_queue_sdk_stub({"first": ["One", " two", " three"], "second": ["Alpha"]},
                              hold_after=1, hold=hold, no_result_for="first")
    conv = AgentSdkLLM("m", sdk=sdk).conversation("sys")
    got: list[str] = []
    agen = conv.ask("first")
    task = asyncio.create_task(_consume_until_cancelled(conv, agen, got))
    for _ in range(50):
        await asyncio.sleep(0)
        if len(got) == 1:
            break
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert [d async for d in conv.ask("second")] == ["Alpha"]
    assert len(sdk.ClaudeSDKClient.instances) == 2          # the stuck client was replaced
    assert not sdk.ClaudeSDKClient.instances[0].connected


# ------------------------------------------------------------------- tts

def test_resampler_handles_decimation_above_two_to_one():
    for src in (22050, 32000, 44100, 48000):
        pcm = sine(1.0, src)
        whole = Resampler(src, 16000).process(pcm) + Resampler(src, 16000).flush()
        for chunk in (2, 1000, 8192):
            r = Resampler(src, 16000)
            out = b"".join(r.process(pcm[i:i + chunk]) for i in range(0, len(pcm), chunk)) + r.flush()
            assert abs(len(out) // 2 - 16000) <= 2, (src, chunk)
            a = np.frombuffer(out, dtype="<i2").astype(np.int32)
            b = np.frombuffer(whole, dtype="<i2").astype(np.int32)
            n = min(len(a), len(b))
            assert np.max(np.abs(a[:n] - b[:n])) <= 1, (src, chunk)


class _FakeStderr:
    def __init__(self, text: bytes) -> None:
        self.text = text

    async def read(self) -> bytes:
        return self.text


class _DeadProcess(FakeProcess):
    def __init__(self) -> None:
        super().__init__([])
        self.stderr = _FakeStderr(b"[piper] [error] Could not load model")

    async def wait(self) -> int:
        self.waited = True
        return 1


@pytest.mark.asyncio
async def test_piper_without_audio_logs_the_exit_code_and_stderr(caplog, tmp_path):
    async def spawn() -> _DeadProcess:
        return _DeadProcess()

    with caplog.at_level(logging.WARNING, logger="pocket_brain.services.tts"):
        tts = PiperTTS("piper", str(tmp_path / "missing.onnx"), spawn=spawn, source_rate=22050, prespawn=False)
        out = [c async for c in tts.synthesize("Hello")]
    assert out == [] and tts.synthesised == 0
    messages = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert any("is not a file" in m for m in messages)
    assert any("exit=1" in m and "Could not load model" in m and "missing.onnx" in m for m in messages)


# ------------------------------------------------------------- framing

def test_reassembler_reports_a_lost_fragment_once_per_message():
    msg = bytes((i * 7) & 0xFF for i in range(1500))
    frags = fragment(B.CHANNEL_CTRL, msg, 100, counter=0)
    assert len(frags) >= 4
    for lost in (0, 1):
        r = Reassembler()
        events = [e for i, f in enumerate(frags) if i != lost for e in r.feed(f)]
        assert [e.code for e in events] == ["bad_frag"], lost
        nxt = fragment(B.CHANNEL_CTRL, b'{"t":"ping"}', 100, counter=len(frags))
        assert [e.kind for e in r.feed(nxt[0])] == ["message"]
        stray = fragment(B.CHANNEL_CTRL, bytes(300), 100, counter=len(frags) + 1)[1]   # a middle out of nowhere
        assert [e.code for e in r.feed(stray)] == ["bad_frag"]


# ------------------------------------------------------------- speaker

@pytest.mark.asyncio
async def test_stale_audio_report_does_not_end_the_current_stream(clock: FakeClock):
    speaker, sink = make(clock, FakeTTS(ms_per_sentence=200))
    task = asyncio.create_task(speaker.say_stream(sentences("One.")))
    await run(clock, task)
    assert speaker.playing
    speaker.on_report(127, "done", 0, 0)                     # a previous stream's late report
    assert speaker.playing
    speaker.on_report(128, "done", 200, 0)
    assert not speaker.playing


# -------------------------------------------------------- device model

def test_confirm_popup_times_out(clock: FakeClock):
    h = DeviceHarness(clock)
    h.connect()
    h.dev.handle(LIST)
    h.dev.handle({"t": "popup.show", "pid": 11, "text": "Sure?", "kind": "confirm", "ok": "Yes", "cancel": "No",
                  "timeout_ms": 1000})
    h.advance(900)
    assert h.dev.popup is not None and h.events("ev.popup") == []
    h.advance(200)
    assert h.events("ev.popup") == [{"t": "ev.popup", "pid": 11, "result": "timeout"}]
    assert h.dev.popup is None


def test_missing_required_field_reports_bad_field(clock: FakeClock):
    h = DeviceHarness(clock)
    h.connect()
    h.dev.handle(LIST)
    for bad in ({"t": "list.item", "sid": 4}, {"t": "popup.show", "pid": 1}, {"t": "mic.start"}, {"t": "time"},
                {"t": "screen.show", "sid": "x", "type": "list"}, {"t": "screen.show", "sid": 5, "type": "list", "keys": 5}):
        h.dev.handle(bad)
        err = h.events("error")[-1]
        assert err["code"] == "bad_field" and err["ref"] == bad["t"], bad
    assert h.dev.screen is not None and h.dev.screen.sid == 4 and h.dev.popup is None and h.dev.capture is None


def test_ptt_hold_survives_a_screen_change(clock: FakeClock):
    h = DeviceHarness(clock)
    h.connect()
    h.dev.handle(TEXT)
    h.dev.select_down()
    h.advance(200)
    assert h.events("ev.ptt") == [{"t": "ev.ptt", "sid": 5, "state": "start", "stream": 1}]
    h.dev.handle({"t": "screen.show", "sid": 6, "type": "list", "items": [{"id": "a", "label": "A"}]})
    h.dev.select_up()
    assert h.events("ev.ptt")[-1] == {"t": "ev.ptt", "sid": 6, "state": "stop", "stream": 1}
    assert h.dev.capture is None
    h.dev.mic_frame(b"\0\0" * 320)
    assert h.audio() == []
    assert h.events("ev.key") == []                           # the release did not select on the new screen
    h.dev.handle(TEXT)
    h.dev.select_down()
    h.advance(50)
    h.dev.handle({"t": "screen.show", "sid": 7, "type": "list", "items": [{"id": "a", "label": "A"}]})
    h.dev.select_up()
    assert h.events("ev.key") == [] and h.events("ev.select") == []   # a short press dropped by the screen change
    h.dev.handle(TEXT)
    h.dev.select_down()
    h.advance(200)
    assert h.events("ev.ptt")[-1] == {"t": "ev.ptt", "sid": 5, "state": "start", "stream": 2}


# ----------------------------------------------------------- websocket

@pytest.mark.asyncio
async def test_origin_header_is_refused_and_deep_json_is_reported():
    got: list[Any] = []
    seen = asyncio.Event()

    async def handler(link: WebSocketLink) -> None:
        async for incoming in link:
            got.append(incoming)
            seen.set()
            break

    async with WebSocketServer(handler, "127.0.0.1", 0) as server:
        uri = f"ws://127.0.0.1:{server.port}"
        with pytest.raises(websockets.exceptions.InvalidStatus) as exc:
            await websockets.asyncio.client.connect(uri, origin="https://evil.example")
        assert exc.value.response.status_code == 403
        client = await connect(uri)                           # no Origin: a device
        await client._ws.send("[" * 1500)
        await asyncio.wait_for(seen.wait(), 5)
        await client.close()
    assert got and got[0].error == "bad_json"

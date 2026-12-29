"""Fakes shared by the tests: no network, no models, no real clocks."""

from __future__ import annotations

import asyncio
from typing import Any, AsyncIterator

import pytest

import pocket_brain.apps  # noqa: F401  registers echo and settings
from pocket_brain.clock import FakeClock, settle
from pocket_brain.config import Settings
from pocket_brain.services import Services
from pocket_brain.services.llm import EchoLLM
from pocket_brain.services.stt import NullSTT
from pocket_brain.services.tts import NullTTS
from pocket_brain.session import SessionRegistry
from pocket_brain.transport.base import Incoming, LinkClosed, parse_text
from pocket_sim.device_model import DEFAULT_CAPS, DEFAULT_SCREEN


class FakeLink:
    """An in-memory ``Link``. ``sent`` collects what the brain sent (dicts
    for JSON, bytes for audio); ``feed_json``/``feed_audio`` queue what the
    device sends."""

    def __init__(self, peer: str = "fake") -> None:
        self._peer = peer
        self._inbox: asyncio.Queue[Incoming | None] = asyncio.Queue()
        self.sent: list[Any] = []
        self.closed = False

    @property
    def peer(self) -> str:
        return self._peer

    async def send_json(self, msg: dict[str, Any]) -> None:
        if self.closed:
            raise LinkClosed()
        self.sent.append(dict(msg))

    async def send_audio(self, data: bytes) -> None:
        if self.closed:
            raise LinkClosed()
        self.sent.append(bytes(data))

    def feed_json(self, msg: dict[str, Any]) -> None:
        self._inbox.put_nowait(Incoming(json=dict(msg)))

    def feed_text(self, text: str) -> None:
        self._inbox.put_nowait(parse_text(text))

    def feed_audio(self, data: bytes) -> None:
        self._inbox.put_nowait(Incoming(audio=bytes(data)))

    def disconnect(self) -> None:
        self._inbox.put_nowait(None)

    def __aiter__(self) -> AsyncIterator[Incoming]:
        return self

    async def __anext__(self) -> Incoming:
        item = await self._inbox.get()
        if item is None:
            self.closed = True
            raise StopAsyncIteration
        return item

    async def close(self) -> None:
        self.closed = True
        self._inbox.put_nowait(None)

    def sent_json(self) -> list[dict[str, Any]]:
        return [m for m in self.sent if isinstance(m, dict)]

    def sent_audio(self) -> list[bytes]:
        return [m for m in self.sent if isinstance(m, bytes)]

    def of_type(self, t: str) -> list[dict[str, Any]]:
        return [m for m in self.sent_json() if m.get("t") == t]

    def last(self, t: str) -> dict[str, Any] | None:
        msgs = self.of_type(t)
        return msgs[-1] if msgs else None

    def clear(self) -> None:
        self.sent.clear()


def hello_dict(dev: str = "dev-1", session: str | None = None, auth: str | None = None, **overrides: Any) -> dict[str, Any]:
    msg: dict[str, Any] = {
        "t": "hello", "proto": 1, "dev": dev, "fw": "test", "model": "sim",
        "screen": dict(DEFAULT_SCREEN), "caps": dict(DEFAULT_CAPS),
        "settings": {"brightness": 80, "volume": 70, "input_mode": "both"},
        "battery": {"pct": -1, "charging": False, "usb": True},
    }
    if session:
        msg["session"] = session
    if auth:
        msg["auth"] = auth
    msg.update(overrides)
    return msg


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(start_ms=1000)


@pytest.fixture
def settings() -> Settings:
    s = Settings()
    s.auth_token = ""
    s.keepalive_s = 10
    s.turn_log = False
    return s


@pytest.fixture
def services(settings: Settings, clock: FakeClock) -> Services:
    return Services(settings=settings, stt=NullSTT(), tts=NullTTS(), llm=EchoLLM(), clock=clock)


@pytest.fixture
def registry(services: Services) -> SessionRegistry:
    return SessionRegistry(services, brain_name="test-brain", keep_s=600)


class Harness:
    """A registry serving one FakeLink, driven from a test."""

    def __init__(self, registry: SessionRegistry, clock: FakeClock) -> None:
        self.registry = registry
        self.clock = clock
        self.link = FakeLink()
        self.task: asyncio.Task[None] | None = None

    async def connect(self, dev: str = "dev-1", session: str | None = None, **overrides: Any) -> "Harness":
        self.link = FakeLink()
        self.task = asyncio.create_task(self.registry.handle(self.link))
        await settle()
        self.link.feed_json(hello_dict(dev, session=session, **overrides))
        await settle(16)                      # a fresh attach reaps the old apps' tasks first
        return self

    @property
    def session(self):  # type: ignore[no-untyped-def]
        return next(iter(self.registry.sessions.values()))

    def sid(self) -> int:
        show = self.link.last("screen.show")
        assert show is not None, "no screen shown"
        return int(show["sid"])

    async def send(self, msg: dict[str, Any], rounds: int = 12) -> None:
        self.link.feed_json(msg)
        await settle(rounds)

    async def select(self, idx: int, item_id: str) -> None:
        await self.send({"t": "ev.select", "sid": self.sid(), "idx": idx, "id": item_id})

    async def select_app(self, app_id: str) -> None:
        """Select the launcher row (or any row) whose id is ``app_id``."""
        show = self.link.last("screen.show")
        items = (show or {}).get("items") or []
        idx = next((i for i, it in enumerate(items) if it.get("id") == app_id), None)
        assert idx is not None, f"no row {app_id!r} on the current screen"
        await self.select(idx, app_id)

    async def key(self, key: str) -> None:
        await self.send({"t": "ev.key", "sid": self.sid(), "key": key})

    async def disconnect(self) -> None:
        self.link.disconnect()
        await settle(16)                      # the detach waits for the cancelled link tasks

    async def finish(self) -> None:
        if self.task is not None and not self.task.done():
            self.link.disconnect()
            await settle(8)
            if not self.task.done():
                self.task.cancel()
                try:
                    await self.task
                except asyncio.CancelledError:
                    pass
        await self.registry.shutdown()


@pytest.fixture
async def harness(registry: SessionRegistry, clock: FakeClock) -> AsyncIterator[Harness]:
    h = Harness(registry, clock)
    yield h
    await h.finish()


# ------------------------------------------------------ voice service fakes

class FakeSttStream:
    """Emits one scripted segment every ``frames_per_segment`` frames and
    the ``tail`` on ``finish()``."""

    def __init__(self, segments: list[str], tail: str, frames_per_segment: int) -> None:
        self.scripted = list(segments)
        self.tail = tail
        self.per = frames_per_segment
        self.frames = 0
        self.texts: list[str] = []
        self._q: asyncio.Queue[str | None] = asyncio.Queue()
        self.finished = False
        self.aborted = False

    def feed(self, pcm: bytes) -> None:
        if self.finished:
            return
        self.frames += 1
        if self.scripted and self.frames % self.per == 0:
            text = self.scripted.pop(0)
            self.texts.append(text)
            self._q.put_nowait(text)

    async def segments(self) -> AsyncIterator[str]:
        while True:
            text = await self._q.get()
            if text is None:
                return
            yield text

    async def finish(self) -> str:
        if not self.finished:
            self.finished = True
            if self.tail and self.frames:
                self.texts.append(self.tail)
            self._q.put_nowait(None)
        return " ".join(self.texts)

    async def abort(self) -> None:
        self.aborted = True
        self.finished = True
        self._q.put_nowait(None)


class FakeSTT:
    name = "fake"

    def __init__(self, segments: tuple[str, ...] = ("hello",), tail: str = "world",
                 frames_per_segment: int = 10) -> None:
        self.segments = segments
        self.tail = tail
        self.per = frames_per_segment
        self.streams: list[FakeSttStream] = []

    def open(self) -> FakeSttStream:
        stream = FakeSttStream(list(self.segments), self.tail, self.per)
        self.streams.append(stream)
        return stream

    async def transcribe(self, pcm: bytes) -> str:
        return " ".join([*self.segments, self.tail]).strip()


class FakeTTS:
    name = "fake"

    def __init__(self, ms_per_sentence: int = 200, chunks: int = 2) -> None:
        self.ms = ms_per_sentence
        self.chunks = chunks
        self.calls: list[str] = []

    async def synthesize(self, text: str) -> AsyncIterator[bytes]:
        self.calls.append(text)
        per = self.ms // self.chunks
        silence = b"\x00\x00" * (16000 * per // 1000)
        for _ in range(self.chunks):
            yield silence
            await asyncio.sleep(0)


class FakeConversation:
    """Bookkeeping as the real adapters do it: the reply is recorded as
    interrupted when ``interrupt()`` was called or the generator was
    cancelled/closed mid-stream; ``interrupts`` counts the calls so a test
    can prove the app asked for the interruption."""

    def __init__(self, llm: "FakeLLM", system: str) -> None:
        self.llm = llm
        self.system = system
        self.history: list[dict[str, Any]] = []
        self._interrupted = False
        self.interrupts = 0

    async def ask(self, user_text: str) -> AsyncIterator[str]:
        self._interrupted = False
        self.history.append({"role": "user", "content": user_text})
        deltas = self.llm.deltas_for(user_text)
        parts: list[str] = []
        try:
            for i, delta in enumerate(deltas):
                if self._interrupted:
                    break
                if self.llm.hold_after is not None and i == self.llm.hold_after:
                    self.llm.held.set()
                    await self.llm.release.wait()
                    if self._interrupted:
                        break
                parts.append(delta)
                yield delta
                await asyncio.sleep(0)
        except (asyncio.CancelledError, GeneratorExit):
            self._interrupted = True
            raise
        finally:
            reply = "".join(parts)
            if self._interrupted:
                if reply:
                    self.history.append({"role": "assistant", "content": reply + " [interrupted]"})
                else:
                    self.history.pop()
            else:
                self.history.append({"role": "assistant", "content": reply})

    async def interrupt(self) -> None:
        self.interrupts += 1
        self._interrupted = True
        self.llm.release.set()

    async def reset(self) -> None:
        self.history = []

    async def close(self) -> None:
        return None


class FakeLLM:
    name = "fake"

    def __init__(self, reply: str = "Hello there. How are you today?", json_result: dict[str, Any] | None = None) -> None:
        self.reply = reply
        self.hold_after: int | None = None
        self.held = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()
        self.conversations: list[FakeConversation] = []
        self.json_calls: list[str] = []
        self.json_result = json_result or {"title": "Weekly sync", "summary": "We discussed the roadmap.",
                                           "action_items": ["Alice: send the deck", "Bob: book the room"]}

    def deltas_for(self, user_text: str) -> list[str]:
        words = self.reply.split(" ")
        return [w if i == 0 else " " + w for i, w in enumerate(words)]

    def conversation(self, system: str) -> FakeConversation:
        conv = FakeConversation(self, system)
        self.conversations.append(conv)
        return conv

    async def complete_json(self, system: str, user_text: str, schema: dict[str, Any], *,
                            max_tokens: int = 4096) -> dict[str, Any]:
        self.json_calls.append(user_text)
        return dict(self.json_result)


@pytest.fixture
def fake_stt() -> FakeSTT:
    return FakeSTT()


@pytest.fixture
def fake_tts() -> FakeTTS:
    return FakeTTS()


@pytest.fixture
def fake_llm() -> FakeLLM:
    return FakeLLM()


@pytest.fixture
def voice_services(settings: Settings, clock: FakeClock, fake_stt: FakeSTT, fake_tts: FakeTTS,
                   fake_llm: FakeLLM, tmp_path) -> Services:
    from pocket_brain.services.notes_store import NotesStore

    settings.notes_dir = str(tmp_path / "notes")
    settings.notes_partial_s = 5          # shorter than the keepalive timeout (3 x 10 s)
    settings.notes_max_s = 3600
    return Services(settings=settings, stt=fake_stt, tts=fake_tts, llm=fake_llm, clock=clock,
                    notes=NotesStore(settings.notes_dir))


@pytest.fixture
async def vharness(voice_services: Services, clock: FakeClock) -> AsyncIterator[Harness]:
    h = Harness(SessionRegistry(voice_services, brain_name="test-brain", keep_s=600), clock)
    yield h
    await h.finish()

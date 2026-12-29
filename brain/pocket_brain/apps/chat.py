"""Chat: push-to-talk question, streamed spoken answer, follow-ups keep the
conversation. The wire sequence of a turn is in the plan (section C):

  ptt start -> footer "Listening...", transcript segments appended while
  speaking -> ptt stop -> tail transcribed -> body resynced -> model deltas
  coalesced into text.append and sentences spoken -> footer restored.

A new push-to-talk during a reply interrupts the model (its history keeps
the partial reply) and flushes the audio. Whatever ends a turn (the answer
finishing, a model error, an interruption, a dropped link) leaves the
footer at the push-to-talk hint and the status bar idle.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass
from typing import Any, AsyncIterator

from ..protocol import limits as L
from ..screens import TextScreen
from ..util.aio import cancelling, join
from ..util.text import take_sentences
from .base import App, MicFrame, register

SYSTEM_PROMPT = (
    "You are a voice assistant living in a small pocket device with a tiny screen and a speaker. "
    "Begin your answer immediately. Your answers are read aloud, so write the way a helpful person "
    "speaks: short sentences, plain words, no markdown, no lists, no headings, no emoji. Keep most "
    "answers under 60 words; go longer only when the person clearly asks for detail. If a question "
    "needs information you do not have, say so in one sentence."
)

COALESCE_CHARS = 120
COALESCE_MS = 150
PROMPT_MARK = "> "

turn_log = logging.getLogger("pocket_brain.turns")


@dataclass
class TurnMarks:
    """Clock seconds of the milestones of one voice turn, for the per-turn
    log line (``TURN_LOG``) and for latency tools."""

    number: int
    stopped: float                      # push-to-talk released
    transcript: float | None = None
    first_delta: float | None = None
    first_audio: float | None = None
    done: float | None = None
    underruns: int = 0
    chars: int = 0
    outcome: str = "ok"

    def ms(self, value: float | None) -> int | None:
        return None if value is None else int(round((value - self.stopped) * 1000))

    def _field(self, value: float | None) -> str:
        """Milliseconds after the release, or ``-`` for a mark the turn
        never reached (interrupted before it spoke, an empty transcript)."""
        ms = self.ms(value)
        return "-" if ms is None else str(ms)

    def line(self, dev: str) -> str:
        return (f"turn dev={dev} n={self.number} outcome={self.outcome} transcript_ms={self._field(self.transcript)} "
                f"first_delta_ms={self._field(self.first_delta)} first_audio_ms={self._field(self.first_audio)} "
                f"done_ms={self._field(self.done)} underruns={self.underruns} chars={self.chars}")


@register
class ChatApp(App):
    id = "chat"
    title = "Chat"
    description = "Talk to a language model"

    async def on_start(self) -> None:
        self.conv: Any = None
        self.stt: Any = None
        self.recording = False
        self.stream: int | None = None
        self.turn: asyncio.Task[Any] | None = None
        self.body_before_turn = ""
        self.turns = 0
        self.marks: TurnMarks | None = None
        try:
            self.conv = self.ctx.services.llm.conversation(SYSTEM_PROMPT)
        except RuntimeError:
            # LLM_PROVIDER=none: say why instead of the generic failure toast.
            self.log.warning("chat opened with no language model (LLM_PROVIDER=none)")
            await self.ctx.toast("No language model configured", timeout_ms=3000)
            await self.ctx.close()          # safe from inside on_start: the worker stops after this callback
            return
        self.screen = TextScreen("Chat", body="", footer=self.ctx.device.ptt_hint(), follow=True, ptt="hold",
                                 on_ptt=self._ptt, on_key=self._key)
        await self.ctx.show(self.screen)
        await self.ctx.status(text="Chat")

    async def on_resume(self) -> None:
        await self.ctx.status(text="Chat", busy=not self._idle)

    async def on_device_change(self, device) -> None:  # type: ignore[override]
        if self._idle:
            await self.screen.set_footer(device.ptt_hint())

    async def on_link_down(self) -> None:
        self.recording = False
        stt, self.stt = self.stt, None
        if stt is not None:
            await stt.abort()
        self.turn = None
        # The session cancels the turn task right after this. Nothing is sent
        # now (the link is down); the footer/busy model is what attach
        # re-sends on resume, so it must say idle.
        await self._restore()

    async def on_stop(self) -> None:
        await self._cancel_turn()
        stt, self.stt = self.stt, None
        if stt is not None:
            await stt.abort()
        await self.ctx.speaker.stop()
        if self.conv is not None:
            with contextlib.suppress(Exception):
                await self.conv.close()

    @property
    def _idle(self) -> bool:
        return not self.recording and (self.turn is None or self.turn.done()) and not self.ctx.speaker.playing

    # ---------------------------------------------------------------- input

    async def _ptt(self, screen: TextScreen, state: str, stream: int) -> None:
        if state == "start":
            # Recording first: the cancelled turn's teardown restores the
            # footer only when nothing new is going on.
            self.recording = True
            await self._cancel_turn()
            await self.ctx.speaker.stop()
            old, self.stt = self.stt, None           # a turn cancelled inside its grace window
            if old is not None:                      # left its stream open: close it
                await old.abort()
            self.body_before_turn = screen.body
            self.stt = self.ctx.services.stt.open()
            self.stream = stream
            await screen.set_footer("Listening...")
            await self.ctx.status(busy=True)
            await screen.append(("\n\n" if screen.body else "") + PROMPT_MARK)
            self.ctx.spawn(self._follow_segments(self.stt, screen), tag="link")
            return
        if not self.recording or self.stt is None:
            return
        self.recording = False
        # self.stt and self.stream stay set: the session still routes frames
        # of this capture for LATE_FRAME_GRACE_MS and they belong in the tail.
        self.turns += 1
        self.marks = TurnMarks(number=self.turns, stopped=self.ctx.clock.monotonic())
        self.turn = self.ctx.spawn(self._finish_and_answer(self.stt, screen), tag="link")

    async def on_audio(self, frame: MicFrame) -> None:
        if self.stt is not None and frame.stream == self.stream:
            self.stt.feed(frame.pcm)                 # a no-op after finish()/abort() in every stream

    async def _key(self, screen: TextScreen, key: str) -> bool:
        if key == "long":
            await self._cancel_turn()
            await self.ctx.speaker.stop()
            await self._restore()
            answer = await self.ctx.popup("New conversation?", ok="Yes", cancel="No")
            if answer == "ok":
                await self.conv.reset()
                await screen.set_body("")
                await self.ctx.toast("New conversation")
            return True
        if key == "select":
            if self.ctx.speaker.playing:
                await self.ctx.speaker.stop()           # text keeps streaming, speech stops
            return True
        return False

    # ----------------------------------------------------------------- turn

    async def _follow_segments(self, stt: Any, screen: TextScreen) -> None:
        async for segment in stt.segments():
            if self.stt is stt and segment:
                await screen.append(segment + " ")

    async def _finish_and_answer(self, stt: Any, screen: TextScreen) -> None:
        try:
            # Late frames behind the stop are still routed for the grace period.
            await self.ctx.clock.sleep(L.LATE_FRAME_GRACE_MS / 1000.0)
            if self.stt is stt:
                self.stt = None
            try:
                text = (await stt.finish()).strip()
            except asyncio.CancelledError:
                await stt.abort()                    # interrupted while transcribing: drop the utterance
                raise
            marks = self.marks
            if marks is not None:
                marks.transcript = self.ctx.clock.monotonic()
            before = self.body_before_turn
            if not text:
                await screen.set_body(before)
                await self.ctx.toast("Didn't catch that")
                self._log_turn("empty")
                return
            await screen.set_body(before + ("\n\n" if before else "") + PROMPT_MARK + text + "\n\n")
            await screen.set_footer("Thinking...")
            await self._answer(text, screen)
        except asyncio.CancelledError:
            # Cut before it spoke (in the grace window, while transcribing,
            # while the model thought): still one line per turn. A no-op when
            # _answer already logged the turn with its playback stream.
            self._log_turn("interrupted")
            raise
        finally:
            # Every exit, including cancellation. While disconnected the sends
            # are dropped and only the model is updated, which is what the
            # resume re-sends.
            await self._restore()

    def _log_turn(self, outcome: str = "ok", stream: Any = None) -> None:
        """Emit the turn's line. ``stream`` is the playback stream the turn
        owned when the caller has it; otherwise the speaker's current one is
        used, but only when it began after this turn's release: the speaker
        keeps its last stream after it finished, and an empty or interrupted
        turn would otherwise report the previous turn's audio marks (as
        negative times)."""
        marks, self.marks = self.marks, None
        if marks is None or not self.ctx.services.settings.turn_log:
            return
        marks.outcome = outcome
        current = stream if stream is not None else self.ctx.speaker.current
        if current is not None and current.began_at is not None and current.began_at >= marks.stopped:
            marks.first_audio = current.began_at
            marks.done = current.done_at
            marks.underruns = current.underruns
        turn_log.info(marks.line(self.ctx.device.dev))

    async def _answer(self, text: str, screen: TextScreen) -> None:
        clock = self.ctx.clock
        sentences: asyncio.Queue[str | None] = asyncio.Queue()

        async def sentence_iter() -> AsyncIterator[str]:
            while True:
                item = await sentences.get()
                if item is None:
                    return
                yield item

        say_task = self.ctx.spawn(self.ctx.speaker.say_stream(sentence_iter()), tag="link")
        agen = self.conv.ask(text)
        buf = ""
        first_unsent: float | None = None
        pending = ""
        first_chunk = True
        try:
            async for delta in agen:
                if not delta:
                    continue
                buf += delta
                if self.marks is not None:
                    self.marks.chars += len(delta)
                    if self.marks.first_delta is None:
                        self.marks.first_delta = clock.monotonic()
                if first_unsent is None:
                    first_unsent = clock.monotonic()
                pending += delta
                done, pending = take_sentences(pending, first_chunk=first_chunk)
                for sentence in done:
                    await sentences.put(sentence)
                    first_chunk = False
                if len(buf) >= COALESCE_CHARS or (clock.monotonic() - first_unsent) * 1000.0 >= COALESCE_MS:
                    await screen.append(buf)
                    buf, first_unsent = "", None
            if buf:
                await screen.append(buf)
            if pending.strip():
                await sentences.put(pending.strip())
        except asyncio.CancelledError:
            await self.conv.interrupt()
            with contextlib.suppress(Exception):
                await agen.aclose()
            if buf:                                   # keep what the model said so far on screen
                await screen.append(buf)
            await sentences.put(None)
            if not say_task.done():
                say_task.cancel()
            stream = self.ctx.speaker.current         # ours, if speech had begun; stop() forgets it
            await self.ctx.speaker.stop()
            self._log_turn("interrupted", stream)
            raise
        except Exception as exc:
            await sentences.put(None)
            await self.ctx.toast(f"Model error: {type(exc).__name__}"[:L.MAX_POPUP_TEXT])
            self._log_turn("model_error")
            return
        finally:
            with contextlib.suppress(Exception):
                await agen.aclose()
        await sentences.put(None)
        try:
            await say_task
        except asyncio.CancelledError:
            if cancelling():                          # the turn itself was cancelled while speaking
                self._log_turn("interrupted", self.ctx.speaker.current)
                raise
        try:
            await self.ctx.speaker.wait_done()
        except asyncio.CancelledError:                # cancelled while the device drains the last chunks
            self._log_turn("interrupted", self.ctx.speaker.current)
            raise
        self._log_turn("ok")

    async def _restore(self) -> None:
        if self.recording:
            return                                    # a new turn already owns the footer
        await self.screen.set_footer(self.ctx.device.ptt_hint())
        await self.ctx.status(busy=False)

    async def _cancel_turn(self) -> None:
        turn, self.turn = self.turn, None
        if turn is not None and not turn.done():
            turn.cancel()
            await join(turn)                          # our own cancellation still propagates


__all__ = ["ChatApp", "SYSTEM_PROMPT"]

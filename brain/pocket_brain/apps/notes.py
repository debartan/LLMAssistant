"""Notes: record a meeting, see the transcript live, get a summary.

The device streams microphone audio for the whole recording (a
brain-started capture, so the user does not have to hold anything). The
transcript grows line by line while recording; a partial copy is saved
every few seconds so nothing is lost if the brain or the link dies; on
stop the model writes a title, a summary and action items and the note is
saved as markdown.

A dropped link ends the recording: what is on screen is saved at once, the
open tail is transcribed in the background and added to that partial, and
on resume the user is asked whether to keep it.
"""

from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime
from typing import Any

from ..protocol import limits as L
from ..screens import Item, ListScreen, RecordingScreen, TextScreen
from ..services.notes_store import Note, Partial
from ..util.aio import cancelling
from ..util.text import chunk_text
from .base import App, MicFrame, register

SUMMARY_SYSTEM = (
    "You turn raw meeting transcripts into concise notes. The transcript comes from automatic "
    "speech recognition and may contain errors; infer the intended meaning. Write the summary as "
    "short plain-text paragraphs. Action items are imperative sentences, one per item, with the "
    "owner's name first when it is clear."
)

SUMMARY_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string", "description": "At most 6 words"},
        "summary": {"type": "string", "description": "2 to 6 sentences"},
        "action_items": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["title", "summary", "action_items"],
    "additionalProperties": False,
}

NEW_ID = "__new__"
RECOVER_ID = "__recover__"

TAIL_WAIT_S = 15.0          # how long on_resume waits for the link-down tail before asking
FOLLOWER_DRAIN_S = 2.0      # how long _collect_tail lets the live follower catch up


@register
class NotesApp(App):
    id = "notes"
    title = "Notes"
    description = "Record a meeting, get a summary"

    async def on_start(self) -> None:
        self.recording = False
        self.stopping = False
        self.interrupted = False
        self.stt: Any = None
        self.stream: int | None = None
        self.lines: list[str] = []
        self.started = datetime.now()
        self.started_mono = 0.0
        self.partial_id = ""
        self.rec: RecordingScreen | None = None
        self.follower: asyncio.Task[Any] | None = None
        self.current_note: Note | None = None
        self.rec_gen = 0                              # bumps per recording; timers check it
        self.tail_done = asyncio.Event()              # the link-down tail has been saved
        self.tail_done.set()
        self.list_screen = ListScreen("Notes", self._items(), on_select=self._select)
        await self.ctx.show(self.list_screen)
        await self.ctx.status(text="Notes")

    async def on_resume(self) -> None:
        await self.ctx.status(text="Notes")
        if self.interrupted:
            # The tail of the interrupted recording may still be transcribing
            # in the background; the question comes after it is on disk.
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self.tail_done.wait(), TAIL_WAIT_S)
            self.interrupted = False
            partial = self.ctx.services.notes.partial()
            answer = await self.ctx.popup("Recording interrupted. Save what we have?", ok="Save", cancel="Discard")
            on_recording = self.rec is not None and self.rec.active
            if partial is not None and answer == "ok":
                await self._recover(partial, replace=on_recording)
                return
            if partial is not None:
                self.ctx.services.notes.delete_partial(partial.id)
            await self.ctx.status(busy=False)        # the recording is over; nothing is processing
            if on_recording:
                await self.ctx.pop()                  # back to the list
            self.rec = None
        if self.list_screen.active:
            await self.list_screen.set_items(self._items(), sel=self.list_screen.sel)

    async def on_stop(self) -> None:
        await self._abort_stt()
        await self.ctx.speaker.stop()

    async def on_link_down(self) -> None:
        if not self.recording:
            return
        self.recording = False
        self.interrupted = True
        stt, self.stt = self.stt, None
        follower, self.follower = self.follower, None
        gen = self.rec_gen
        # What is on screen, before the first await: a crash or a slow tail
        # cannot lose it.
        self.ctx.services.notes.save_partial(self.partial_id, self.started, self.lines)
        if self.rec is not None:
            # The device stopped capturing with the link and the brain does
            # not restart it; the re-show on reconnect is built from this.
            self.rec.elapsed_ms = max(0, int((self.ctx.clock.monotonic() - self.started_mono) * 1000))
            await self.rec.set_state("paused", hint="Interrupted")
        await self.ctx.status(busy=False)            # model only; _recover sets it again while summarising
        self.tail_done = asyncio.Event()
        # The tail transcription takes seconds: not inline, so the reconnect
        # handshake is not held up; untagged, so the link-down cancellation
        # leaves it alone.
        self.ctx.spawn(self._finish_tail(stt, follower, gen))

    async def _finish_tail(self, stt: Any, follower: asyncio.Task[Any] | None, gen: int) -> None:
        try:
            if stt is not None:
                with contextlib.suppress(Exception):
                    await self._collect_tail(stt, follower)
            if self.interrupted and self.rec_gen == gen:    # on_resume has not resolved it yet
                self.ctx.services.notes.save_partial(self.partial_id, self.started, self.lines)
                if self.rec is not None:
                    await self.rec.set_lines(self.lines)
        finally:
            self.tail_done.set()

    # ----------------------------------------------------------------- list

    def _items(self) -> list[Item]:
        store = self.ctx.services.notes
        rows: list[Item] = []
        partial = store.partial()
        if partial is not None:
            rows.append(Item(id=RECOVER_ID, label="Recover unsaved", value="!", data=partial))
        rows.append(Item(id=NEW_ID, label="+ New recording"))
        for note in store.list(limit=60):
            rows.append(Item(id=note.id, label=note.title, value=note.date.strftime("%m-%d"), data=note))
        return rows

    async def _select(self, screen: ListScreen, index: int, item: Item) -> None:
        if item.id == NEW_ID:
            await self._start_recording()
        elif item.id == RECOVER_ID:
            await self._recover(item.data)
        else:
            note = self.ctx.services.notes.get(item.id)
            if note is None:
                await self.ctx.toast("Note not found")
                await screen.set_items(self._items())
                return
            await self._show_note(note)

    # ------------------------------------------------------------ recording

    async def _start_recording(self) -> None:
        self.lines = []
        self.started = datetime.now()
        self.started_mono = self.ctx.clock.monotonic()
        self.partial_id = f"{self.started:%Y%m%d-%H%M%S}-recording"
        self.stopping = False
        self.interrupted = False
        self.rec_gen += 1
        self.rec = RecordingScreen("Recording", state="recording", hint="press to stop", on_key=self._rec_key)
        await self.ctx.show(self.rec)
        self.stt = self.ctx.services.stt.open()
        self.stream = await self.ctx.mic_start(max_s=self.ctx.services.settings.notes_max_s)
        self.recording = True
        await self.ctx.status(busy=True)
        self.follower = self.ctx.spawn(self._follow_segments(self.stt, self.rec), tag="link")
        self.ctx.spawn(self._partial_saver(self.rec_gen))
        self.ctx.spawn(self._auto_stop(self.rec_gen))

    async def on_audio(self, frame: MicFrame) -> None:
        # self.stt stays set through the grace window after a stop, so the
        # last frames reach the tail; it is cleared by _finish.
        if self.stt is not None and frame.stream == self.stream:
            self.stt.feed(frame.pcm)

    async def _follow_segments(self, stt: Any, screen: RecordingScreen) -> None:
        async for segment in stt.segments():
            if self.stt is stt and segment:
                self.lines.append(segment)
                await screen.add_line(segment)

    async def _partial_saver(self, gen: int) -> None:
        period = max(1, self.ctx.services.settings.notes_partial_s)
        saved = 0
        while self.recording and self.rec_gen == gen:
            await self.ctx.clock.sleep(period)
            if not self.recording or self.rec_gen != gen:
                break
            if len(self.lines) != saved:
                self.ctx.services.notes.save_partial(self.partial_id, self.started, self.lines)
                saved = len(self.lines)

    async def _auto_stop(self, gen: int) -> None:
        await self.ctx.clock.sleep(max(1, self.ctx.services.settings.notes_max_s))
        if self.recording and self.rec_gen == gen:    # this recording, not a later one
            await self.ctx.toast("Recording limit reached")
            await self._stop_recording()

    async def _rec_key(self, screen: RecordingScreen, key: str) -> bool:
        if key == "select":
            if self.recording:
                await self._stop_recording()
            return True
        if key == "back":
            if self.recording:
                answer = await self.ctx.popup("Stop and save?", ok="Save", cancel="Keep going")
                if answer == "ok" and self.recording:
                    await self._stop_recording()
                return True
            return self.stopping                        # swallow back while the note is being written
        return True

    async def _stop_recording(self) -> None:
        if self.stopping or not self.recording:
            return
        self.stopping = True
        self.recording = False
        # self.stt stays set until _finish has waited out the grace window.
        await self.ctx.mic_stop()
        await self.ctx.status(busy=True)
        if self.rec is not None:
            await self.rec.set_state("processing", hint="Finishing transcript...")
        self.ctx.spawn(self._finish(self.stt))

    async def _collect_tail(self, stt: Any, follower: asyncio.Task[Any] | None = None) -> None:
        """Transcribe the open tail, let the follower drain, then add every
        text it has not copied into ``lines``."""
        await stt.finish()
        if follower is not None and not follower.done():
            try:
                await asyncio.wait_for(asyncio.shield(follower), FOLLOWER_DRAIN_S)
            except (asyncio.CancelledError, Exception):
                if cancelling():                      # our own cancellation, not the follower's
                    raise
        texts = list(stt.texts)
        if len(texts) > len(self.lines):
            self.lines.extend(t for t in texts[len(self.lines):] if t)

    async def _finish(self, stt: Any) -> None:
        await self.ctx.clock.sleep(L.LATE_FRAME_GRACE_MS / 1000.0)
        if self.stt is stt:
            self.stt = None
        if stt is not None:
            follower, self.follower = self.follower, None
            await self._collect_tail(stt, follower)
        duration = int(self.ctx.clock.monotonic() - self.started_mono)
        if self.rec is not None:
            await self.rec.set_state("processing", hint="Summarising...")
        note = await self._summarise("\n".join(self.lines).strip(), self.started, duration)
        self.ctx.services.notes.save(note)
        self.ctx.services.notes.delete_partial(self.partial_id)
        self.stopping = False
        await self.ctx.status(busy=False)
        await self.list_screen.set_items(self._items())
        await self._show_note(note, replace=True)

    async def _recover(self, partial: Partial, replace: bool = False) -> None:
        await self.ctx.status(busy=True)
        await self.ctx.toast("Summarising...")
        note = await self._summarise(partial.transcript, partial.started, 0)
        self.ctx.services.notes.save(note)
        self.ctx.services.notes.delete_partial(partial.id)
        await self.ctx.status(busy=False)
        await self.list_screen.set_items(self._items())
        await self._show_note(note, replace=replace)

    async def _summarise(self, transcript: str, when: datetime, duration: int) -> Note:
        if not transcript:
            return Note.new(when, duration, "Empty recording", "No speech was transcribed.", [], "")
        try:
            data = await self.ctx.services.llm.complete_json(
                SUMMARY_SYSTEM,
                f"Transcript recorded {when:%Y-%m-%d %H:%M}, {duration} seconds long:\n\n{transcript}",
                SUMMARY_SCHEMA, max_tokens=4096)
            title = str(data.get("title") or "").strip() or " ".join(transcript.split()[:5])
            summary = str(data.get("summary") or "")
            items = [str(x) for x in data.get("action_items", []) if str(x).strip()]
        except Exception:
            self.log.exception("summary failed; saving the transcript only")
            title = " ".join(transcript.split()[:5]) or "Untitled"
            summary = transcript[:400]
            items = []
        return Note.new(when, duration, title, summary, items, transcript)

    # -------------------------------------------------------------- viewing

    async def _show_note(self, note: Note, replace: bool = False) -> None:
        self.current_note = note
        body = note.summary.strip()
        if note.action_items:
            body += "\n\nAction items\n" + "\n".join(f"- {x}" for x in note.action_items)
        screen = TextScreen(note.title, body=body, footer=note.date.strftime("%Y-%m-%d %H:%M"), follow=False,
                            on_key=self._note_key)
        await self.ctx.show(screen, replace=replace)
        self.rec = None

    async def _note_key(self, screen: TextScreen, key: str) -> bool:
        if key == "long":
            await self._show_transcript(self.current_note)
            return True
        return False

    async def _show_transcript(self, note: Note) -> None:
        cap = self.ctx.device.text_cap
        pages = chunk_text(note.transcript or "(empty)", max(500, cap // 2))
        state = {"page": 0}

        def footer() -> str:
            return f"{state['page'] + 1}/{len(pages)}  press for more" if len(pages) > 1 else "Transcript"

        async def key(screen: TextScreen, k: str) -> bool:
            if k == "select" and len(pages) > 1:
                state["page"] = (state["page"] + 1) % len(pages)
                await screen.set_body(pages[state["page"]])
                await screen.set_footer(footer())
                return True
            return False

        screen = TextScreen("Transcript", body=pages[0], footer=footer(), follow=False, on_key=key)
        await self.ctx.show(screen)

    async def _abort_stt(self) -> None:
        self.recording = False
        stt, self.stt = self.stt, None
        if stt is not None:
            with contextlib.suppress(Exception):
                await stt.abort()


__all__ = ["NotesApp", "SUMMARY_SCHEMA", "SUMMARY_SYSTEM"]

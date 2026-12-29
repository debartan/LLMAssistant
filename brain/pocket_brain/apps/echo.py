"""Echo: record a push-to-talk capture and play it straight back. The
brain for the firmware's audio-loopback milestone, and the simplest proof
that the whole audio path works in both directions."""

from __future__ import annotations

from ..protocol import limits as L
from ..screens import TextScreen
from .base import App, MicFrame, register


@register
class EchoApp(App):
    id = "echo"
    title = "Echo"
    description = "Records what you say and plays it back"

    async def on_start(self) -> None:
        self.buffer = bytearray()
        self.recording = False
        self.screen = TextScreen("Echo", body="", footer=self.ctx.device.ptt_hint(), follow=True,
                                 ptt="hold", on_ptt=self._ptt, on_key=self._key)
        await self.ctx.show(self.screen)
        await self.ctx.status(text="Echo")

    async def on_resume(self) -> None:
        await self.ctx.status(text="Echo")

    async def on_device_change(self, device) -> None:  # type: ignore[override]
        if not self.recording and not self.ctx.speaker.playing:
            await self.screen.set_footer(device.ptt_hint())

    async def on_link_down(self) -> None:
        self.recording = False
        # Model only (the link is down): the resume re-sends an idle footer.
        await self.screen.set_footer(self.ctx.device.ptt_hint())
        await self.ctx.status(busy=False)

    async def on_stop(self) -> None:
        await self.ctx.speaker.stop()

    async def _ptt(self, screen: TextScreen, state: str, stream: int) -> None:
        if state == "start":
            if self.ctx.speaker.playing:
                await self.ctx.speaker.stop()
            self.buffer = bytearray()
            self.recording = True
            self.stream = stream
            await screen.set_footer("Listening...")
            await self.ctx.status(busy=True)
        else:
            if not self.recording:
                return
            self.recording = False
            pcm = bytes(self.buffer)
            seconds = len(pcm) / (L.SAMPLE_RATE * L.BYTES_PER_SAMPLE)
            if not pcm:
                await screen.append("(nothing recorded)\n")
                await screen.set_footer(self.ctx.device.ptt_hint())
                await self.ctx.status(busy=False)
                return
            await screen.append(f"Recorded {seconds:.1f} s, playing back\n")
            await screen.set_footer("Playing...")
            self.ctx.spawn(self._play(pcm), tag="link")

    async def _play(self, pcm: bytes) -> None:
        try:
            await self.ctx.speaker.play_pcm(pcm)
            await self.ctx.speaker.wait_done()
        finally:
            if not self.recording:
                await self.screen.set_footer(self.ctx.device.ptt_hint())
                await self.ctx.status(busy=False)

    async def on_audio(self, frame: MicFrame) -> None:
        # Echo plays back at the stop event itself, so frames that arrive in
        # the grace window behind it are not part of the recording.
        if self.recording and frame.stream == self.stream:
            self.buffer += frame.pcm

    async def _key(self, screen: TextScreen, key: str) -> bool:
        if key == "long":
            await screen.set_body("")
            return True
        return False

"""Acceptance checker for a device: this tool plays the brain.

    python tools/device_check.py                      # listen on ws://0.0.0.0:8765/
    python tools/device_check.py --port 9000 --timeout 90
    python tools/device_check.py --sim                # check the tool itself with the simulator

Point the device at this machine and follow the prompts. Every check waits
for what the firmware must send (see docs/PROTOCOL.md); the table at the
end is the firmware's milestone-2 acceptance test. Checks that need a
finger on the device say so; the rest run by themselves. ``--skip`` takes
a comma-separated list of check ids (list,text,meter,recording,popup,
settings,audio,mic,robust,keepalive,reconnect).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import secrets
import sys
import time
from array import array
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pocket_brain.audio_out import PlaybackStream  # noqa: E402
from pocket_brain.clock import RealClock  # noqa: E402
from pocket_brain.protocol import audio as A  # noqa: E402
from pocket_brain.protocol import limits as L  # noqa: E402
from pocket_brain.protocol import messages as M  # noqa: E402
from pocket_brain.protocol.messages import ProtocolError  # noqa: E402
from pocket_brain.transport.base import BLE_AUDIO_PROFILE, Incoming, Link  # noqa: E402
from pocket_brain.transport.websocket import WebSocketServer  # noqa: E402
from pocket_sim.audio_io import tone  # noqa: E402

CHECK_IDS = ("hello", "ping", "list", "text", "meter", "recording", "popup", "settings", "audio", "mic",
             "robust", "keepalive", "reconnect")
KEEPALIVE_S = 3


@dataclass
class Check:
    id: str
    name: str
    passed: bool
    detail: str = ""

    def __str__(self) -> str:
        return f"{'PASS' if self.passed else 'FAIL'}  {self.name}" + (f": {self.detail}" if self.detail else "")


class Disconnected(Exception):
    pass


class DeviceCheck:
    def __init__(self, host: str, port: int, *, timeout: float, sim: bool, skip: set[str],
                 ble: bool = False, ble_name: str | None = None, ble_scan: float = 10.0) -> None:
        self.host, self.port = host, port
        self.timeout = timeout
        self.sim = sim
        self.skip = skip
        self.checks: list[Check] = []
        self.links: asyncio.Queue[tuple[Link, asyncio.Future[None]]] = asyncio.Queue()
        self.link: Link | None = None
        self.release: asyncio.Future[None] | None = None
        self.inbox: asyncio.Queue[Incoming | None] = asyncio.Queue()
        self.reader: asyncio.Task[None] | None = None
        self.session = "check-" + secrets.token_hex(4)
        self.hello: M.Hello | None = None
        self.caps: dict[str, Any] = {}
        self.mic_fmt = "pcm16"
        self.spk_fmt = "pcm16"
        self.sid = 0
        self.pid = 0
        self.stream = L.BRAIN_STREAM_MIN
        self.errors: list[dict[str, Any]] = []
        self.audio_reports: list[tuple[float, dict[str, Any]]] = []
        self.frames: list[tuple[float, A.AudioHeader, bytes]] = []
        self.settings: dict[str, Any] = {}
        self.playback: PlaybackStream | None = None
        self.pings_from_device = 0
        self.sim_client: Any = None
        self.sim_task: asyncio.Task[Any] | None = None
        self.bound_port = port
        self.ble = ble                     # be a BLE central instead of a WebSocket server
        self.ble_name = ble_name
        self.ble_scan = ble_scan
        self.ble_task: asyncio.Task[None] | None = None
        self._ble_stop = False

    # ------------------------------------------------------------ plumbing

    async def handler(self, link: Link) -> None:
        done: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        await self.links.put((link, done))
        with contextlib.suppress(asyncio.CancelledError):
            await done

    async def accept(self, timeout: float) -> None:
        link, done = await asyncio.wait_for(self.links.get(), timeout)
        self.link, self.release = link, done
        self.inbox = asyncio.Queue()
        self.reader = asyncio.create_task(self._read(link))

    async def _read(self, link: Link) -> None:
        try:
            async for incoming in link:
                await self.inbox.put(incoming)
        except Exception:
            pass
        await self.inbox.put(None)

    async def drop_link(self) -> None:
        if self.reader is not None:
            self.reader.cancel()
            with contextlib.suppress(BaseException):
                await self.reader
        if self.link is not None:
            with contextlib.suppress(Exception):
                await self.link.close()
        if self.release is not None and not self.release.done():
            self.release.set_result(None)
        self.link = self.reader = self.release = None

    async def send(self, msg: M.Message) -> None:
        assert self.link is not None
        await self.link.send_json(msg.to_dict())

    async def send_audio(self, data: bytes) -> None:
        assert self.link is not None
        await self.link.send_audio(data)

    def _absorb(self, msg: dict[str, Any], at: float) -> None:
        """Side effects of messages every check must tolerate."""
        t = msg.get("t")
        if t == "ping":
            asyncio.ensure_future(self.send(M.Pong(t_ms=msg.get("ts"))))
            self.pings_from_device += 1
        elif t == "error":
            self.errors.append(msg)
        elif t == "ev.audio":
            self.audio_reports.append((at, msg))
            if self.playback is not None and msg.get("stream") == self.playback.stream:
                self.playback.on_report(str(msg.get("state")), int(msg.get("played_ms", 0)),
                                        int(msg.get("buffered_ms", 0)))
        elif t == "ev.settings":
            self.settings.update({k: v for k, v in msg.items() if k != "t"})

    async def expect(self, t: str, timeout: float | None = None, **fields: Any) -> dict[str, Any]:
        """The next message of type ``t`` whose fields match; everything else
        in between is absorbed. Raises on timeout, disconnect or a message
        that fails the protocol's own validation."""
        deadline = time.monotonic() + (self.timeout if timeout is None else timeout)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"no {t} within {self.timeout if timeout is None else timeout:.0f} s")
            try:
                incoming = await asyncio.wait_for(self.inbox.get(), remaining)
            except asyncio.TimeoutError:
                raise TimeoutError(f"no {t} within {self.timeout if timeout is None else timeout:.0f} s") from None
            at = time.monotonic()
            if incoming is None:
                raise Disconnected("the device disconnected")
            if incoming.audio is not None:
                try:
                    header, payload = A.unpack_audio(incoming.audio)
                except ProtocolError as exc:
                    raise AssertionError(f"bad audio frame: {exc}") from None
                self.frames.append((at, header, payload))
                continue
            if incoming.error:
                raise AssertionError(f"device sent invalid text ({incoming.error}): {incoming.raw!r}")
            msg = incoming.json or {}
            self._absorb(msg, at)
            if msg.get("t") == t and all(msg.get(k) == v for k, v in fields.items()):
                try:
                    M.from_dict(msg)
                except ProtocolError as exc:
                    raise AssertionError(f"invalid {t}: {exc}") from None
                return msg

    async def drain(self, seconds: float) -> None:
        """Absorb traffic for a while (audio frames, reports, pings)."""
        with contextlib.suppress(TimeoutError, Disconnected):
            await self.expect("__never__", seconds)

    def next_sid(self) -> int:
        self.sid += 1
        return self.sid

    def next_pid(self) -> int:
        self.pid += 1
        return self.pid

    def next_stream(self) -> int:
        self.stream = self.stream + 1 if self.stream < L.BRAIN_STREAM_MAX else L.BRAIN_STREAM_MIN
        return self.stream

    async def operator(self, text: str, sim_action: Callable[[Any], Any] | None = None) -> None:
        """Ask the operator to do something on the device; in --sim mode do
        it on the simulated device instead."""
        if self.sim:
            if sim_action is not None and self.sim_client is not None:
                await asyncio.sleep(0.3)
                sim_action(self.sim_client.model)
            return
        print(f"\n>> ON THE DEVICE: {text}", flush=True)

    async def _check(self, check_id: str, name: str, coro: Awaitable[str | None]) -> bool:
        if check_id in self.skip:
            self.checks.append(Check(check_id, name, True, "skipped"))
            with contextlib.suppress(Exception):
                coro.close()  # type: ignore[attr-defined]
            return True
        print(f"-- {name}", flush=True)
        try:
            detail = await coro
            self.checks.append(Check(check_id, name, True, detail or ""))
            return True
        except Disconnected as exc:
            self.checks.append(Check(check_id, name, False, str(exc)))
            raise
        except Exception as exc:
            self.checks.append(Check(check_id, name, False, f"{type(exc).__name__}: {exc}"))
            return False

    # -------------------------------------------------------------- checks

    async def c_hello(self) -> str:
        msg = await self.expect("hello", self.timeout)
        hello = M.from_dict(msg)
        assert isinstance(hello, M.Hello)
        if hello.proto != L.PROTO_VERSION:
            await self.send(M.Bye(reason="proto", supported=[L.PROTO_VERSION]))
            raise AssertionError(f"proto {hello.proto}, expected {L.PROTO_VERSION}")
        self.hello = hello
        self.caps = dict(hello.caps)
        for key in ("mic", "spk", "screens"):
            if not isinstance(self.caps.get(key), list) or not self.caps[key]:
                raise AssertionError(f"hello.caps.{key} missing or empty")
        missing = [s for s in ("list", "text", "meter", "recording") if s not in self.caps["screens"]]
        if missing:
            raise AssertionError(f"device does not declare screens {missing}")
        self.mic_fmt = "adpcm" if "adpcm" in self.caps["mic"] else str(self.caps["mic"][0])
        self.spk_fmt = "pcm16" if "pcm16" in self.caps["spk"] else str(self.caps["spk"][0])
        if self.ble and "adpcm" in self.caps["spk"]:
            self.spk_fmt = "adpcm"          # PROTOCOL.md section 10: adpcm both ways over BLE
        await self._welcome(resumed=False)
        await self.send(M.StatusSet(text="CHECK", busy=False))
        return (f"dev={hello.dev} fw={hello.fw} model={hello.model} mic={self.caps['mic']} spk={self.caps['spk']} "
                f"screen={hello.screen} max_msg={self.caps.get('max_msg')} text_cap={self.caps.get('text_cap')}")

    def _audio_params(self) -> tuple[int, int, int]:
        """(chunk_ms, preroll_ms, ahead_ms) as the brain's session picks them
        for the link this check runs on (PROTOCOL.md sections 6 and 10)."""
        play_buf = int(self.caps.get("play_buf_ms", L.DEFAULT_PLAY_BUF_MS))
        if self.ble:
            p = BLE_AUDIO_PROFILE
            return p.chunk_ms, p.preroll_ms, L.ahead_ms_for(play_buf, cap=p.ahead_ms, margin=p.ahead_margin_ms)
        return L.DEFAULT_CHUNK_MS, L.DEFAULT_PREROLL_MS, L.ahead_ms_for(play_buf)

    async def _welcome(self, *, resumed: bool) -> None:
        chunk_ms, preroll_ms, ahead = self._audio_params()
        now = time.time()
        tz = int(-time.timezone / 60) if not time.localtime().tm_isdst else int(-time.altzone / 60)
        await self.send(M.Welcome(proto=L.PROTO_VERSION, brain="device-check", session=self.session, resumed=resumed,
                                  time=int(now), tz_offset_min=tz,
                                  audio={"mic": self.mic_fmt, "spk": self.spk_fmt, "chunk_ms": chunk_ms,
                                         "preroll_ms": preroll_ms, "ahead_ms": ahead},
                                  keepalive_s=KEEPALIVE_S))

    async def c_ping(self) -> str:
        rtts = []
        for _ in range(3):
            ts = int(time.monotonic() * 1000) & 0x7FFFFFFF
            t0 = time.monotonic()
            await self.send(M.Ping(t_ms=ts))
            pong = await self.expect("pong", 2.0)
            if pong.get("ts") != ts:
                raise AssertionError(f"pong ts {pong.get('ts')} != {ts}")
            rtts.append((time.monotonic() - t0) * 1000)
            await asyncio.sleep(0.1)
        await self.send(M.Time(time=int(time.time()), tz_offset_min=0))
        return "rtt " + " / ".join(f"{r:.0f}" for r in rtts) + " ms"

    async def c_list(self) -> str:
        sid = self.next_sid()
        items = [M.ListItemData("first", "First row"), M.ListItemData("second", "Second row", "ok"),
                 M.ListItemData("third", "Third row")]
        await self.send(M.ScreenShow(sid=sid, type="list", title="Check list", items=items, sel=0))
        await self.operator("move the cursor to 'Second row' and press SELECT",
                            lambda m: (m.press("down"), m.press("select")))
        ev = await self.expect("ev.select", sid=sid)
        if ev.get("id") != "second" or ev.get("idx") != 1:
            raise AssertionError(f"selected idx={ev.get('idx')} id={ev.get('id')}, expected 1/second")
        await self.send(M.ListItem(sid=sid, idx=2, label="Third row *", value="new"))
        await self.send(M.ListSel(sid=sid, idx=2))
        await self.operator("the cursor should now sit on 'Third row *' (value 'new'); press SELECT if so, BACK if not",
                            lambda m: m.press("select"))
        ev2 = await self.expect("ev.select", sid=sid)
        if ev2.get("idx") != 2:
            raise AssertionError(f"after list.sel the device selected idx {ev2.get('idx')}")
        await self.operator("press BACK", lambda m: m.press("back"))
        key = await self.expect("ev.key", sid=sid)
        if key.get("key") != "back":
            raise AssertionError(f"got key {key.get('key')}, expected back")
        return "select, list.item, list.sel, back"

    async def c_text(self) -> str:
        sid = self.next_sid()
        await self.send(M.ScreenShow(sid=sid, type="text", title="Check text", body="Line 1\n", footer="appending...",
                                     follow=True))
        for n in range(2, 30):
            await self.send(M.TextAppend(sid=sid, text=f"Line {n}: the quick brown fox jumps over the lazy dog\n"))
            await asyncio.sleep(0.03)
        await self.send(M.TextFooter(sid=sid, footer="press SELECT"))
        await self.operator("the text should have scrolled to 'Line 29'; press SELECT", lambda m: m.press("select"))
        key = await self.expect("ev.key", sid=sid)
        if key.get("key") != "select":
            raise AssertionError(f"got key {key.get('key')}, expected select")
        await self.send(M.TextBody(sid=sid, body="Body replaced.\nNow hold SELECT for a long press."))
        await self.send(M.TextTitle(sid=sid, title="Check long"))
        await self.operator("hold SELECT for a long press", lambda m: m.press("long"))
        key = await self.expect("ev.key", sid=sid)
        if key.get("key") != "long":
            raise AssertionError(f"got key {key.get('key')}, expected long")
        sid2 = self.next_sid()
        await self.send(M.ScreenShow(sid=sid2, type="text", title="Forced keys", body="UP and DOWN go to the brain here.",
                                     footer="press UP then DOWN", keys=["up", "down"]))
        await self.operator("press UP, then DOWN", lambda m: (m.press("up"), m.press("down")))
        k1 = await self.expect("ev.key", sid=sid2)
        k2 = await self.expect("ev.key", sid=sid2)
        if (k1.get("key"), k2.get("key")) != ("up", "down"):
            raise AssertionError(f"got {k1.get('key')}, {k2.get('key')}; expected up, down")
        return "append x28, footer, body, title, select, long, forced up/down"

    async def c_meter(self) -> str:
        sid = self.next_sid()
        await self.send(M.ScreenShow(sid=sid, type="meter", title="Check meter", label="Progress", value=0,
                                     mode="progress", text="0%"))
        for v in range(0, 101, 5):
            await self.send(M.MeterSet(sid=sid, value=v, text=f"{v}%"))
            await asyncio.sleep(0.08)
        await self.send(M.MeterSet(sid=sid, label="Level", text="done"))
        await self.operator("the bar should be full; press SELECT", lambda m: m.press("select"))
        key = await self.expect("ev.key", sid=sid)
        if key.get("key") != "select":
            raise AssertionError(f"got key {key.get('key')}, expected select")
        return "21 meter.set steps, label change"

    async def c_recording(self) -> str:
        sid = self.next_sid()
        await self.send(M.ScreenShow(sid=sid, type="recording", title="Check rec", state="recording", elapsed_ms=0,
                                     lines=["first line"], hint="press BACK"))
        for n in range(2, 9):
            await self.send(M.RecLine(sid=sid, text=f"line {n} of the transcript"))
            await asyncio.sleep(0.25)
        await self.send(M.RecLine(sid=sid, text="line 8 replaced", replace=True))
        await self.send(M.RecState(sid=sid, state="processing", hint="processing; press BACK"))
        await self.operator("you should see the last lines ending in 'line 8 replaced' and state processing; press BACK",
                            lambda m: m.press("back"))
        key = await self.expect("ev.key", sid=sid)
        if key.get("key") != "back":
            raise AssertionError(f"got key {key.get('key')}, expected back")
        return "rec.line x8 (one replace), rec.state processing"

    async def c_popup(self) -> str:
        sid = self.next_sid()
        await self.send(M.ScreenShow(sid=sid, type="text", title="Check popup", body="Popups next.", footer=""))
        pid = self.next_pid()
        await self.send(M.PopupShow(pid=pid, text="Confirm with OK", kind="confirm", ok="OK", cancel="Cancel"))
        await self.operator("choose OK on the popup", lambda m: m.press("select"))
        ev = await self.expect("ev.popup", pid=pid)
        if ev.get("result") != "ok":
            raise AssertionError(f"result {ev.get('result')}, expected ok")
        pid = self.next_pid()
        await self.send(M.PopupShow(pid=pid, text="Choose Cancel", kind="confirm", ok="OK", cancel="Cancel"))
        await self.operator("choose Cancel", lambda m: (m.press("down"), m.press("select")))
        ev = await self.expect("ev.popup", pid=pid)
        if ev.get("result") != "cancel":
            raise AssertionError(f"result {ev.get('result')}, expected cancel")
        pid = self.next_pid()
        t0 = time.monotonic()
        await self.send(M.PopupShow(pid=pid, text="This toast times out", kind="toast", timeout_ms=1500))
        await self.operator("do nothing; the toast should vanish by itself")
        ev = await self.expect("ev.popup", 5.0, pid=pid)
        took = (time.monotonic() - t0) * 1000
        if ev.get("result") != "timeout" or not 1200 <= took <= 2500:
            raise AssertionError(f"toast result {ev.get('result')} after {took:.0f} ms")
        pid = self.next_pid()
        await self.send(M.PopupShow(pid=pid, text="Hidden by the brain", kind="confirm", ok="OK", cancel="No"))
        await asyncio.sleep(0.5)
        await self.send(M.PopupHide(pid=pid))
        await self.operator("the popup should be gone; press BACK", lambda m: m.press("back"))
        key = await self.expect("ev.key", sid=sid)
        if key.get("key") != "back":
            raise AssertionError(f"got key {key.get('key')}, expected back (was the popup still up?)")
        return f"ok, cancel, toast timeout after {took:.0f} ms, popup.hide"

    async def c_settings(self) -> str:
        assert self.hello is not None
        before = dict(self.hello.settings)
        target = 55 if before.get("brightness") != 55 else 60
        await self.send(M.SettingsSet(brightness=target))
        ev = await self.expect("ev.settings", 3.0)
        if ev.get("brightness") != target:
            raise AssertionError(f"ev.settings brightness {ev.get('brightness')}, expected {target}")
        if "brightness" in before:
            await self.send(M.SettingsSet(brightness=int(before["brightness"])))
            await self.expect("ev.settings", 3.0)
        return f"brightness {before.get('brightness')} -> {target} -> {before.get('brightness')}"

    def _new_playback(self) -> PlaybackStream:
        play_buf = int(self.caps.get("play_buf_ms", L.DEFAULT_PLAY_BUF_MS))
        chunk_ms, preroll_ms, ahead = self._audio_params()

        async def send_json(msg: M.Message) -> None:
            await self.send(msg)

        stream = PlaybackStream(send_json, self.send_audio, RealClock(), stream=self.next_stream(), fmt=self.spk_fmt,
                                chunk_ms=chunk_ms, preroll_ms=preroll_ms, ahead_ms=ahead,
                                play_buf_ms=play_buf)
        self.playback = stream
        return stream

    async def c_audio(self) -> str:
        sid = self.next_sid()
        await self.send(M.ScreenShow(sid=sid, type="text", title="Check audio", body="Playing a 2 s tone.", footer=""))
        stream = self._new_playback()
        pcm = tone(2.0, 440.0, 0.3)
        self.audio_reports.clear()

        async def play() -> None:
            await stream.send(pcm)
            await stream.end()

        task = asyncio.create_task(play())
        t0 = time.monotonic()
        try:
            done = await self.expect("ev.audio", 8.0, stream=stream.stream, state="done")
        finally:
            if not task.done():
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
            self.playback = None
        took = (time.monotonic() - t0) * 1000
        reports = [m for _, m in self.audio_reports if m.get("stream") == stream.stream]
        underruns = [m for m in reports if m.get("state") == "underrun"]
        playing = [m for m in reports if m.get("state") == "playing"]
        played = int(done.get("played_ms", 0))
        if not 1850 <= played <= 2150:
            raise AssertionError(f"played_ms {played}, expected about 2000")
        if underruns:
            raise AssertionError(f"{len(underruns)} underrun reports")
        if len(playing) < 4:
            raise AssertionError(f"only {len(playing)} playing reports (expected one per ~250 ms)")
        return f"done after {took:.0f} ms, played {played} ms, {len(playing)} reports, no underrun"

    async def c_interrupt(self) -> str:
        stream = self._new_playback()
        pcm = tone(3.0, 330.0, 0.3)

        async def play() -> None:
            await stream.send(pcm)
            await stream.end()

        task = asyncio.create_task(play())
        try:
            await self.expect("ev.audio", 5.0, stream=stream.stream, state="playing")
            t0 = time.monotonic()
            await stream.stop()
            stopped = await self.expect("ev.audio", 2.0, stream=stream.stream, state="stopped")
            took = (time.monotonic() - t0) * 1000
        finally:
            if not task.done():
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
            self.playback = None
        # Over BLE the frames already handed to the central's stack cross the
        # air before the stop does (section 10): allow a second there.
        limit = 1000 if self.ble else 500
        if took > limit:
            raise AssertionError(f"stopped report took {took:.0f} ms (limit {limit} ms)")
        return f"stopped after {took:.0f} ms at played {stopped.get('played_ms')} ms"

    async def c_mic(self) -> str:
        sid = self.next_sid()
        await self.send(M.ScreenShow(sid=sid, type="text", title="Check mic", body="Say something for one second.",
                                     footer=""))
        stream = self.next_stream()
        self.frames.clear()
        t0 = time.monotonic()
        await self.send(M.MicStart(stream=stream, fmt=self.mic_fmt))
        feeder = asyncio.create_task(self._sim_feed_mic()) if self.sim else None
        try:
            await self.drain(1.0)
            await self.send(M.MicStop(stream=stream))
            t_stop = time.monotonic()
            await self.drain(0.4)
        finally:
            if feeder is not None:
                feeder.cancel()
                with contextlib.suppress(BaseException):
                    await feeder
        frames = [(at, h, p) for at, h, p in self.frames if h.stream == stream]
        if len(frames) < 40:
            raise AssertionError(f"{len(frames)} frames in 1 s (expected about 50)")
        bad_fmt = [h for _, h, _ in frames if h.fmt_name != self.mic_fmt]
        if bad_fmt:
            raise AssertionError(f"{len(bad_fmt)} frames with fmt {bad_fmt[0].fmt_name}, expected {self.mic_fmt}")
        seqs = [h.seq for _, h, _ in frames]
        gaps = sum(1 for a, b in zip(seqs, seqs[1:]) if (a + 1) & 0xFFFF != b)
        if gaps:
            raise AssertionError(f"{gaps} sequence gaps in {len(frames)} frames")
        late = [at for at, _, _ in frames if at > t_stop + 0.25]
        if late:
            raise AssertionError(f"{len(late)} frames arrived more than 250 ms after mic.stop")
        durations = {round(A.payload_duration_ms(h.fmt, p)) for _, h, p in frames}
        if durations != {L.MIC_FRAME_MS}:
            raise AssertionError(f"frame durations {sorted(durations)} ms, expected {L.MIC_FRAME_MS}")
        pcm = b"".join(A.decode_from(h.fmt, p) for _, h, p in frames)
        samples = array("h", pcm)
        rms = (sum(s * s for s in samples) / max(1, len(samples))) ** 0.5 / 32768.0
        first = (frames[0][0] - t0) * 1000
        return f"{len(frames)} frames, first after {first:.0f} ms, seq contiguous, level {rms:.3f} rms"

    async def c_robust(self) -> str:
        assert self.link is not None
        sid = self.next_sid()
        await self.send(M.ScreenShow(sid=sid, type="text", title="Check robust", body="", footer=""))
        self.errors.clear()
        # A link may refuse to emit oversize JSON itself (the BLE link does);
        # the checker needs the raw path to exercise the device's too_big.
        send_raw = getattr(self.link, "send_json_unchecked", self.link.send_json)
        await send_raw({"t": "text.append", "sid": sid, "text": "x" * (L.MAX_JSON_BYTES + 400)})
        err = await self.expect("error", 3.0)
        if err.get("code") != "too_big":
            raise AssertionError(f"oversize message got error {err.get('code')}, expected too_big")
        await self.link.send_json({"t": "future.thing", "payload": 1})
        await self.link.send_json({"t": "text.append", "sid": 9999, "text": "stale"})
        await self.link.send_json({"t": "text.append", "sid": sid, "text": "still here", "extra_field": True})
        ts = 4242
        await self.send(M.Ping(t_ms=ts))
        await self.expect("pong", 2.0, ts=ts)
        # PROTOCOL.md section 7: a device may answer an unknown t with
        # unknown_type (debug builds) and a non-current sid with no_screen;
        # both are permitted. Anything else (bad_field for the extra field,
        # section 11) is a violation.
        tolerated = ("too_big", "unknown_type", "no_screen")
        stray = [e for e in self.errors if e.get("code") not in tolerated]
        if stray:
            raise AssertionError(f"unexpected errors: {stray}")
        reported = sorted({str(e.get("code")) for e in self.errors if e.get("code") in ("unknown_type", "no_screen")})
        note = f" (device reported {', '.join(reported)})" if reported else ""
        return "too_big reported; unknown type, stale sid and extra field tolerated" + note

    async def c_keepalive(self) -> str:
        before = self.pings_from_device
        t0 = time.monotonic()
        deadline = t0 + KEEPALIVE_S * 2 + 1
        while self.pings_from_device == before and time.monotonic() < deadline:
            await self.drain(0.25)
        if self.pings_from_device == before:
            raise AssertionError(f"no ping from the device within {KEEPALIVE_S * 2 + 1} s (keepalive_s={KEEPALIVE_S})")
        return f"device pinged after {(time.monotonic() - t0):.1f} s of silence"

    async def c_reconnect(self) -> str:
        sid = self.next_sid()
        await self.send(M.ScreenShow(sid=sid, type="text", title="Reconnect", body="Link will drop now.", footer=""))
        await asyncio.sleep(0.3)
        t0 = time.monotonic()
        await self.drop_link()
        if self.sim:
            self.sim_task = asyncio.create_task(self._run_sim(resume=True))
        try:
            await self.accept(timeout=10.0)
        except asyncio.TimeoutError:
            raise AssertionError("no reconnection within 10 s") from None
        msg = await self.expect("hello", 5.0)
        took = time.monotonic() - t0
        hello = M.from_dict(msg)
        assert isinstance(hello, M.Hello)
        if hello.session != self.session:
            raise AssertionError(f"hello.session {hello.session!r} != {self.session!r}")
        await self._welcome(resumed=True)
        await self.send(M.StatusSet(text="CHECK", busy=False))
        await self.send(M.ScreenShow(sid=sid, type="text", title="Resumed", body="Session resumed. Done.", footer=""))
        # Over BLE the central has to notice the drop, reconnect, re-encrypt and
        # re-discover before the hello can flow: allow 8 s there.
        limit = 8.0 if self.ble else 3.0 + L.RECONNECT_BACKOFF_S[0]
        if took > limit:
            raise AssertionError(f"reconnected after {took:.1f} s (limit {limit:.0f} s)")
        return f"reconnected with the session token after {took:.1f} s"

    # ---------------------------------------------------------------- sim

    async def _sim_feed_mic(self) -> None:
        """The simulated device has no microphone: feed a tone while the
        brain-started capture is open, like the firmware's I2S task would."""
        from pocket_sim.audio_io import frames_20ms

        encoder = A.AdpcmEncoder()
        frames = list(frames_20ms(tone(3.0, 220.0, 0.2)))
        start = time.monotonic()
        sent = 0
        while sent < len(frames):                 # paced by the wall clock, not by sleep granularity
            due = min(len(frames), int((time.monotonic() - start) * 1000 / L.MIC_FRAME_MS) + 1)
            model = self.sim_client.model if self.sim_client is not None else None
            while sent < due:
                if model is not None and model.capture is not None:
                    model.mic_frame(frames[sent], encoder)
                sent += 1
            await asyncio.sleep(0.005)

    async def _run_sim(self, *, resume: bool = False) -> None:
        from pocket_sim.client import SimClient

        if resume:
            await asyncio.sleep(L.RECONNECT_BACKOFF_S[0])
        client = SimClient(f"ws://127.0.0.1:{self.bound_port}", dev="sim-check",
                           session=self.session if resume else None)
        await client.connect()
        self.sim_client = client
        try:
            await client.run()
        finally:
            with contextlib.suppress(Exception):
                await client.close()

    # ----------------------------------------------------------------- ble

    async def _run_ble(self) -> None:
        """BLE mode: this process is the central. Connect to the device, hand
        the link to the checks, and reconnect whenever a check drops it (the
        reconnect check) until the run ends."""
        from pocket_brain.transport.ble_bridge import BleLink, _DisconnectHook, bleak_connector

        connect = bleak_connector(None, self.ble_name, self.ble_scan)
        while not self._ble_stop:
            hook = _DisconnectHook()
            try:
                client, address = await connect(hook)
                link = BleLink(client, address)
                hook.bind(link.on_disconnected)
                await link.start()
                if not client.is_connected:
                    link.on_disconnected()
                info = await link.read_info()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print(f"ble: {type(exc).__name__}: {exc}", flush=True)
                if "CharacteristicNotFound" in type(exc).__name__:
                    connect.forget_cache()        # stale Windows GATT cache: discover afresh
                await asyncio.sleep(1.0)
                continue
            print(f"ble: connected to {address}, mtu {link.mtu}, info {info}", flush=True)
            try:
                await self.handler(link)
            finally:
                with contextlib.suppress(Exception):
                    await link.close()

    # ----------------------------------------------------------------- run

    async def run(self) -> int:
        if self.ble:
            who = f" named {self.ble_name!r}*" if self.ble_name else ""
            print(f"device_check over BLE: scanning for the service{who} (timeout {self.timeout:.0f} s per step)")
            self.ble_task = asyncio.create_task(self._run_ble())
            try:
                return await self._run_checks()
            finally:
                self._ble_stop = True
                self.ble_task.cancel()
                with contextlib.suppress(BaseException):
                    await self.ble_task
        async with WebSocketServer(self.handler, self.host, self.port) as server:
            self.bound_port = server.port
            print(f"device_check listening on ws://{self.host}:{server.port}/ (timeout {self.timeout:.0f} s per step)")
            if self.sim:
                self.sim_task = asyncio.create_task(self._run_sim())
            else:
                print("Point the device at this machine and wait for the hello...")
            return await self._run_checks()

    async def _run_checks(self) -> int:
        try:
            await self.accept(timeout=self.timeout)
        except asyncio.TimeoutError:
            print("no device connected")
            return 2
        try:
            if not await self._check("hello", "hello: valid, proto 1, caps, welcome sent", self.c_hello()):
                return 1
            await self._check("ping", "ping/pong round trip x3", self.c_ping())
            await self._check("list", "list screen: select, list.item, list.sel, back", self.c_list())
            await self._check("text", "text screen: append/body/title/footer, select, long, forced keys",
                              self.c_text())
            await self._check("meter", "meter screen: progress animation", self.c_meter())
            await self._check("recording", "recording screen: lines, replace, state", self.c_recording())
            await self._check("popup", "popups: confirm ok/cancel, toast timeout, popup.hide", self.c_popup())
            await self._check("settings", "settings.set round trip", self.c_settings())
            await self._check("audio", "audio: 2 s paced playback, reports, done", self.c_audio())
            await self._check("audio", "audio: stop mid-stream", self.c_interrupt())
            await self._check("mic", "mic: brain capture, ordered 20 ms frames, stop", self.c_mic())
            await self._check("robust", "robustness: too_big, unknown type, stale sid, extra field",
                              self.c_robust())
            await self._check("keepalive", f"keepalive: device pings after {KEEPALIVE_S} s", self.c_keepalive())
            await self._check("reconnect", f"reconnect: resumes the session within {8 if self.ble else 3} s",
                              self.c_reconnect())
            await asyncio.sleep(0.3)
        except Disconnected:
            pass
        finally:
            self._ble_stop = True                 # the final drop must not trigger a BLE reconnect
            await self.drop_link()
            if self.sim_task is not None:
                self.sim_task.cancel()
                with contextlib.suppress(BaseException):
                    await self.sim_task
        print()
        for check in self.checks:
            print(check)
        failed = [c for c in self.checks if not c.passed]
        print(f"\n{len(self.checks) - len(failed)}/{len(self.checks)} checks passed")
        return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--timeout", type=float, default=60.0, help="seconds to wait for the operator or the device")
    parser.add_argument("--skip", default="", help="comma-separated check ids to skip")
    parser.add_argument("--sim", action="store_true", help="run against the in-process simulator (self-test)")
    parser.add_argument("--ble", action="store_true",
                        help="be a BLE central (bleak) instead of a WebSocket server; needs the ble extra")
    parser.add_argument("--ble-name", default=None, help="BLE: only accept devices whose name starts with this")
    parser.add_argument("--ble-scan", type=float, default=10.0, help="BLE: scan timeout in seconds")
    args = parser.parse_args(argv)
    skip = {s.strip() for s in args.skip.split(",") if s.strip()}
    unknown = skip - set(CHECK_IDS)
    if unknown:
        parser.error(f"unknown check ids {sorted(unknown)}; known: {', '.join(CHECK_IDS)}")
    host = "127.0.0.1" if args.sim and args.host == "0.0.0.0" else args.host
    port = 0 if args.sim and args.port == 8765 else args.port
    return asyncio.run(DeviceCheck(host, port, timeout=args.timeout, sim=args.sim, skip=skip,
                                   ble=args.ble, ble_name=args.ble_name, ble_scan=args.ble_scan).run())


if __name__ == "__main__":
    sys.exit(main())

"""Run the brain conformance checks against a ws:// brain.

    python -m tests.conformance.runner ws://localhost:8765

Every check is independent of transport details and uses only what a real
device would do, through ``DeviceModel``. The brain must expose the
``echo`` app in its launcher.
"""

from __future__ import annotations

import asyncio
import statistics
import sys
import time
from dataclasses import dataclass
from typing import Any

from pocket_brain.protocol import audio as A
from pocket_brain.protocol import limits as L
from pocket_brain.protocol.catalogue import BRAIN_TO_DEVICE, load_schema
from pocket_brain.protocol.schema_check import SchemaError, validate
from pocket_brain.transport.base import dump_json
from pocket_sim.audio_io import frames_20ms, tone
from pocket_sim.client import SimClient


@dataclass
class Check:
    name: str
    passed: bool
    detail: str = ""

    def __str__(self) -> str:
        return f"{'PASS' if self.passed else 'FAIL'}  {self.name}" + (f": {self.detail}" if self.detail else "")


class ConformanceRunner:
    def __init__(self, uri: str, *, fast: bool = True) -> None:
        self.uri = uri
        self.fast = fast
        self.checks: list[Check] = []

    def _ok(self, name: str, detail: str = "") -> None:
        self.checks.append(Check(name, True, detail))

    def _fail(self, name: str, detail: str = "") -> None:
        self.checks.append(Check(name, False, detail))

    async def _check(self, name: str, coro: Any) -> None:
        try:
            detail = await coro
            self._ok(name, detail or "")
        except Exception as exc:
            self._fail(name, f"{type(exc).__name__}: {exc}")

    async def run(self) -> list[Check]:
        client = SimClient(self.uri, dev="conformance-1")
        t0 = time.monotonic()
        await client.connect()
        try:
            await self._check("handshake: welcome, status, screen within 1 s", self.handshake(client, t0))
            await self._check("ping is answered with the same ts", self.ping(client))
            await self._check("unknown type and field are tolerated", self.unknown(client))
            await self._check("oversized message gets error too_big", self.too_big(client))
            await self._check("malformed field gets error bad_field, link stays", self.bad_field(client))
            await self._check("stale sid events are ignored", self.stale(client))
            await self._check("launcher select opens the echo app", self.open_echo(client))
            await self._check("audio: play/end/stop semantics, stream ids, pacing", self.audio(client))
            await self._check("interruption flushes within one chunk", self.interrupt(client))
            await self._check("message sizes fit BLE", self.sizes(client))
            await self._check("brain messages match their schemas", self.schemas(client))
            token = client.model.session
            await client.close()
            await self._check("reconnect with session resumes the screen", self.resume(token))
            await self._check("reconnect without session starts at the launcher", self.fresh())
        finally:
            if client.link is not None:
                await client.close()
        return self.checks

    # -- checks

    async def handshake(self, client: SimClient, t0: float) -> str:
        welcome = await client.wait_json("welcome", 1.0)
        if welcome.get("proto") != L.PROTO_VERSION:
            raise AssertionError(f"proto {welcome.get('proto')}")
        for key in ("session", "audio", "keepalive_s", "time"):
            if key not in welcome:
                raise AssertionError(f"welcome lacks {key}")
        audio = welcome.get("audio", {})
        for side in ("mic", "spk"):
            if audio.get(side) not in client.model.caps[side]:
                raise AssertionError(f"welcome.audio.{side}={audio.get(side)!r} not in device caps "
                                     f"{client.model.caps[side]}")
        await client.wait_json("status.set", 1.0)
        show = await client.wait_json("screen.show", 1.0)
        if show.get("type") != "list":
            raise AssertionError("first screen is not a list")
        self.welcome = welcome
        return f"{(time.monotonic() - t0) * 1000:.0f} ms"

    async def ping(self, client: SimClient) -> str:
        mark = client.mark()
        client.send_raw({"t": "ping", "ts": 4242})
        pong = await client.wait_json("pong", 1.0, since=mark)
        if pong.get("ts") != 4242:
            raise AssertionError(f"pong ts {pong.get('ts')}")
        return ""

    async def unknown(self, client: SimClient) -> str:
        mark = client.mark()
        client.send_raw({"t": "ev.future", "x": 1})
        client.send_raw({"t": "ping", "ts": 1, "novel": {"a": 1}})
        await client.wait_json("pong", 1.0, since=mark)
        errors = [m for m in client.received[mark:] if isinstance(m, dict) and m.get("t") == "error"]
        if errors:
            raise AssertionError(f"brain sent {errors[0]}")
        if not client.model.connected:
            raise AssertionError("brain closed the link")
        return ""

    async def too_big(self, client: SimClient) -> str:
        mark = client.mark()
        client.send_raw({"t": "ping", "ts": 2, "pad": "x" * (L.MAX_JSON_BYTES + 100)})
        err = await client.wait_json("error", 1.0, since=mark)
        if err.get("code") != "too_big":
            raise AssertionError(f"error code {err.get('code')}")
        return ""

    async def bad_field(self, client: SimClient) -> str:
        mark = client.mark()
        sid = client.model.current_sid or 1
        client.send_raw({"t": "ev.key", "sid": sid, "key": "sideways"})
        err = await client.wait_json("error", 1.0, since=mark)
        if err.get("code") != "bad_field":
            raise AssertionError(f"error code {err.get('code')}")
        client.send_raw({"t": "ping", "ts": 9})
        await client.wait_json("pong", 1.0, since=mark)
        if not client.model.connected:
            raise AssertionError("brain closed the link over a bad field")
        return ""

    async def schemas(self, client: SimClient) -> str:
        """Every brain message must match its JSON schema, and the device
        must never have had to report an error about one (bad_audio,
        bad_field, too_big and bad_json come from DeviceModel)."""
        cache: dict[str, dict[str, Any]] = {}
        bad: list[str] = []
        seen = 0
        for m in client.received:
            if not isinstance(m, dict) or m.get("t") not in BRAIN_TO_DEVICE:
                continue                      # unknown types are tolerated (section 11)
            seen += 1
            t = m["t"]
            try:
                validate(m, cache.setdefault(t, load_schema(t)))
            except SchemaError as exc:
                bad.append(f"{t}: {exc}")
        reported = [m for m in client.model.sent_log if isinstance(m, dict) and m.get("t") == "error"]
        if reported:
            bad += [f"device reported {m.get('code')} ({m.get('ref')}): {m.get('msg')}" for m in reported]
        if bad:
            raise AssertionError("; ".join(bad[:3]) + (f" (+{len(bad) - 3} more)" if len(bad) > 3 else ""))
        return f"{seen} messages validated"

    async def fresh(self) -> str:
        """Reconnecting with no session token starts a new session at the launcher."""
        client = SimClient(self.uri, dev="conformance-1")
        await client.connect()
        try:
            welcome = await client.wait_json("welcome", 1.0)
            if welcome.get("resumed"):
                raise AssertionError("brain resumed a session the device did not name")
            await client.wait_json("status.set", 1.0)
            show = await client.wait_json("screen.show", 1.0)
            if show.get("type") != "list":
                raise AssertionError(f"fresh connection shows {show.get('type')}, expected the launcher list")
            return ""
        finally:
            await client.close()

    async def stale(self, client: SimClient) -> str:
        mark = client.mark()
        sid = client.model.current_sid or 0
        client.send_raw({"t": "ev.select", "sid": sid + 1000, "idx": 0, "id": "echo"})
        client.send_raw({"t": "ping", "ts": 3})
        await client.wait_json("pong", 1.0, since=mark)
        shows = [m for m in client.received[mark:] if isinstance(m, dict) and m.get("t") == "screen.show"]
        if shows:
            raise AssertionError("a stale select changed the screen")
        return ""

    async def open_echo(self, client: SimClient) -> str:
        screen = client.model.screen
        assert screen is not None
        idx = next((i for i, it in enumerate(screen.items) if it.get("id") == "echo"), None)
        if idx is None:
            raise AssertionError("launcher has no echo app")
        mark = client.mark()
        client.send_raw({"t": "ev.select", "sid": screen.sid, "idx": idx, "id": "echo"})
        show = await client.wait_json("screen.show", 2.0, since=mark)
        if show.get("type") != "text" or show.get("ptt") not in ("hold", "toggle"):
            raise AssertionError(f"echo screen {show.get('type')} ptt={show.get('ptt')}")
        return ""

    async def _speak(self, client: SimClient, seconds: float) -> int:
        """Hold push-to-talk and feed a tone; return the mic stream id."""
        model = client.model
        model.select_down()
        for _ in range(50):
            if model.capture is not None:
                break
            await asyncio.sleep(0.02)
        if model.capture is None:
            raise AssertionError("push-to-talk did not start a capture")
        stream = model.capture.stream
        encoder = A.AdpcmEncoder()
        for frame in frames_20ms(tone(seconds)):
            client.mic_frame(frame, encoder)
            if not self.fast:
                await asyncio.sleep(0.02)
        model.select_up()
        return stream

    async def audio(self, client: SimClient) -> str:
        model = client.model
        audio_cfg = self.welcome.get("audio", {})
        ahead = int(audio_cfg.get("ahead_ms", L.DEFAULT_AHEAD_MS))
        chunk = int(audio_cfg.get("chunk_ms", L.DEFAULT_CHUNK_MS))
        preroll = int(audio_cfg.get("preroll_ms", L.DEFAULT_PREROLL_MS))
        mark = client.mark()
        stream = await self._speak(client, 1.5)
        if not L.DEVICE_STREAM_MIN <= stream <= L.DEVICE_STREAM_MAX:
            raise AssertionError(f"device stream id {stream}")
        play = await client.wait_json("audio.play", 5.0, since=mark)
        if not L.BRAIN_STREAM_MIN <= int(play["stream"]) <= L.BRAIN_STREAM_MAX:
            raise AssertionError(f"brain stream id {play['stream']}")
        if play.get("fmt") != audio_cfg.get("spk"):
            raise AssertionError(f"play fmt {play.get('fmt')} differs from welcome {audio_cfg.get('spk')}")
        max_buffered = 0.0
        frames = 0
        deadline = time.monotonic() + 15
        ended = False
        while time.monotonic() < deadline:
            if model.play is not None:
                max_buffered = max(max_buffered, model.play.buffered_ms)
            frames = sum(1 for h, _ in client.audio_rx if h.stream == play["stream"])
            if any(isinstance(m, dict) and m.get("t") == "audio.end" and m.get("stream") == play["stream"]
                   for m in client.received[mark:]):
                ended = True
                if model.play is None:
                    break
            await asyncio.sleep(0.02)
        if not ended:
            raise AssertionError("no audio.end")
        if frames == 0:
            raise AssertionError("no audio frames for the play stream")
        if model.dropped_audio:
            raise AssertionError(f"{model.dropped_audio} frames with a wrong stream id")
        limit = ahead + chunk + preroll + 60
        if max_buffered > limit:
            raise AssertionError(f"device buffer reached {max_buffered:.0f} ms > {limit}")
        reports = [m for m in client.model.sent_log if isinstance(m, dict) and m.get("t") == "ev.audio"
                   and m.get("stream") == play["stream"]]
        if not any(m.get("state") == "done" for m in reports):
            raise AssertionError("device never reported done (playback did not drain)")
        return f"{frames} frames, max buffered {max_buffered:.0f} ms (limit {limit}), {len(reports)} reports"

    async def interrupt(self, client: SimClient) -> str:
        model = client.model
        mark = client.mark()
        await self._speak(client, 3.0)
        play = await client.wait_json("audio.play", 5.0, since=mark)
        for _ in range(100):
            if model.play is not None and model.play.started:
                break
            await asyncio.sleep(0.02)
        if model.play is None:
            raise AssertionError("playback did not start")
        chunk = int(self.welcome.get("audio", {}).get("chunk_ms", L.DEFAULT_CHUNK_MS))
        mark2 = client.mark()
        t0 = time.monotonic()
        model.select_down()                              # new push-to-talk during playback
        stop = await client.wait_json("audio.stop", 2.0, since=mark2)
        took = (time.monotonic() - t0) * 1000
        for _ in range(50):
            if model.capture is not None:
                break
            await asyncio.sleep(0.02)
        model.select_up()
        if stop.get("stream") not in (None, play["stream"]):
            raise AssertionError(f"stop names stream {stop.get('stream')}")
        late = sum(1 for i in range(mark2, len(client.received))
                   if isinstance(client.received[i], bytes) and client.received_at[i] > t0 + (took + chunk + 50) / 1000)
        if late:
            raise AssertionError(f"{late} audio frames arrived after the stop")
        await asyncio.sleep(0.5)
        return f"audio.stop after {took:.0f} ms"

    async def sizes(self, client: SimClient) -> str:
        """No brain JSON message may exceed the hard limit, and screens must
        stay small enough to cross a BLE link in a few fragments."""
        return describe_sizes(client.received)

    async def resume(self, token: str | None) -> str:
        if not token:
            raise AssertionError("no session token from welcome")
        client = SimClient(self.uri, dev="conformance-1", session=token)
        await client.connect()
        try:
            welcome = await client.wait_json("welcome", 1.0)
            if not welcome.get("resumed"):
                raise AssertionError("brain did not resume the session")
            await client.wait_json("status.set", 1.0)
            show = await client.wait_json("screen.show", 1.0)
            if show.get("type") != "text":
                raise AssertionError(f"resumed screen is {show.get('type')}, expected the echo text screen")
            return f"sid {show.get('sid')}"
        finally:
            await client.close()


def describe_sizes(received: list[Any]) -> str:
    """Raise on any JSON message over the limit or a median screen.show at
    or above the BLE target; return a one-line summary otherwise."""
    sizes = [len(dump_json(m).encode("utf-8")) for m in received if isinstance(m, dict)]
    shows = [len(dump_json(m).encode("utf-8")) for m in received
             if isinstance(m, dict) and m.get("t") == "screen.show"]
    if not sizes:
        raise AssertionError("no brain messages seen")
    biggest = max(sizes)
    if biggest > L.MAX_JSON_BYTES:
        raise AssertionError(f"a brain message of {biggest} bytes exceeds {L.MAX_JSON_BYTES}")
    median_show = statistics.median(shows) if shows else 0
    if median_show >= L.TARGET_JSON_BYTES:
        raise AssertionError(f"median screen.show is {median_show:.0f} bytes, target < {L.TARGET_JSON_BYTES}")
    return f"max {biggest} B, median screen.show {median_show:.0f} B over {len(sizes)} messages"


async def run_conformance(uri: str, *, fast: bool = True) -> list[Check]:
    return await ConformanceRunner(uri, fast=fast).run()


def main(argv: list[str] | None = None) -> int:
    uri = (argv or sys.argv[1:] or ["ws://127.0.0.1:8765"])[0]
    checks = asyncio.run(run_conformance(uri))
    for check in checks:
        print(check)
    failed = [c for c in checks if not c.passed]
    print(f"{len(checks) - len(failed)}/{len(checks)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

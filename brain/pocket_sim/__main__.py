"""``pocket-sim ws://host:port``: a simulated device.

    pocket-sim ws://localhost:8765                 window renderer
    pocket-sim ws://localhost:8765 --tui           text renderer on stdout
    pocket-sim ... --wav question.wav              Space (or Enter) held feeds the WAV as the microphone
    pocket-sim ... --mtu 500 --rate-kbps 120 --latency 30 --jitter 10   emulate a BLE link
    pocket-sim ... --script steps.txt              drive the device from a script, exit 0 when it passes

Script steps, one per line (``#`` comments): ``press up|down|select|back|long``,
``tap X Y``, ``ptt FILE.wav`` (hold select while feeding the file),
``hold MS`` (hold select for MS without audio), ``wait MS``,
``expect_screen TYPE``, ``expect_title TEXT``, ``expect_text_contains TEXT``,
``wait_screen TYPE [TIMEOUT_MS]``, ``wait_title TEXT [TIMEOUT_MS]``,
``wait_audio_done [TIMEOUT_MS]``, ``wait_text_contains TEXT [TIMEOUT_MS]``, ``quit``.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import sys
import time
from pathlib import Path
from typing import Any

from pocket_brain.protocol import audio as A

from .audio_io import SpeakerSink, frames_20ms, load_wav_16k
from .ble_shim import BleShim
from .client import SimClient
from .renderer_tui import TuiRenderer


class ScriptError(Exception):
    pass


class Simulator:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        shim = None
        if args.mtu or args.rate_kbps or args.latency or args.jitter:
            shim = lambda link: BleShim(link, mtu=args.mtu or 517, rate_kbps=args.rate_kbps or float("inf"),  # noqa: E731
                                        latency_ms=args.latency or 0.0, jitter_ms=args.jitter or 0.0)
        # An emulated BLE link gets a device that only speaks ADPCM, as the
        # BLE firmware will, so the brain negotiates the section-10 formats.
        caps = {"mic": ["adpcm"], "spk": ["adpcm"]} if shim is not None else None
        self.client = SimClient(args.uri, dev=args.dev, wrap_link=shim, caps=caps)
        self.sink = SpeakerSink(args.out_dir, live=args.speaker)
        self.client.on_audio_payload = self.sink.on_payload
        self.client.on_incoming = self._on_incoming
        self.wav = load_wav_16k(args.wav) if args.wav else None
        self.renderer: Any = None
        self._feeder: asyncio.Task[None] | None = None

    def _on_incoming(self, incoming: Any) -> None:
        msg = incoming.json
        if isinstance(msg, dict) and msg.get("t") in ("audio.end", "audio.stop"):
            stream = msg.get("stream")
            if stream is not None:
                asyncio.get_running_loop().call_later(0.5, self.sink.finish, stream)

    # -- microphone feeding

    def ptt_down(self) -> None:
        if self.wav is not None and self._feeder is None:
            self._feeder = asyncio.create_task(self._feed(self.wav))

    def ptt_up(self) -> None:
        if self._feeder is not None:
            self._feeder.cancel()
            self._feeder = None

    async def _feed(self, pcm: bytes) -> None:
        """Send frames while the model is capturing; wait for capture start first."""
        model = self.client.model
        encoder = A.AdpcmEncoder()
        for _ in range(50):
            if model.capture is not None:
                break
            await asyncio.sleep(0.02)
        try:
            for frame in frames_20ms(pcm):
                if model.capture is None:
                    break
                self.client.mic_frame(frame, encoder)
                if not self.args.fast:
                    await asyncio.sleep(0.02)
        finally:
            self._feeder = None

    # -- main loop

    async def run(self) -> int:
        await self.client.connect()
        if self.args.tui or self.args.script:
            self.renderer = TuiRenderer(self.client.model, out=sys.stdout if self.args.tui else None)
            if not self.args.tui:
                self.renderer.draw = lambda: None    # type: ignore[method-assign]
        else:
            try:
                from .renderer_window import WindowRenderer

                self.renderer = WindowRenderer(self.client.model, on_ptt_down=self.ptt_down, on_ptt_up=self.ptt_up)
            except Exception as exc:
                print(f"window renderer unavailable ({exc}); using text output")
                self.renderer = TuiRenderer(self.client.model)
        code = 0
        try:
            if self.args.script:
                code = await self._run_script(Path(self.args.script))
            else:
                while not self.client.closed.is_set() and getattr(self.renderer, "alive", True):
                    self.renderer.draw()
                    pump = getattr(self.renderer, "pump", None)
                    if pump is not None:
                        pump()
                    await asyncio.sleep(0.02)
        finally:
            self.sink.close()
            await self.client.close()
            self.renderer.close()
        return code

    async def _run_script(self, path: Path) -> int:
        lines = [ln.strip() for ln in path.read_text(encoding="utf-8").splitlines()]
        for n, line in enumerate(lines, start=1):
            if not line or line.startswith("#"):
                continue
            try:
                await self._step(line)
            except (ScriptError, TimeoutError) as exc:
                print(f"{path}:{n}: {line}: {exc}")
                return 1
            self.renderer.draw()
        print(f"{path}: ok")
        return 0

    async def _step(self, line: str) -> None:
        parts = line.split()
        cmd, args = parts[0], parts[1:]
        model = self.client.model

        async def _wait(pred, timeout_ms: int, what: str) -> None:  # type: ignore[no-untyped-def]
            deadline = time.monotonic() + timeout_ms / 1000
            while not pred():
                if time.monotonic() > deadline:
                    raise ScriptError(f"timed out waiting for {what}")
                await asyncio.sleep(0.02)

        if cmd == "press":
            if args[0] == "select":
                model.select_down()
                await asyncio.sleep(0.05)
                model.select_up()
            elif args[0] == "long":
                model.long_press()
            else:
                model.press(args[0])
            await asyncio.sleep(0.1)
        elif cmd == "tap":
            model.tap(int(args[0]), int(args[1]))
            await asyncio.sleep(0.1)
        elif cmd == "hold":
            model.select_down()
            await asyncio.sleep(int(args[0]) / 1000)
            model.select_up()
        elif cmd == "ptt":
            pcm = load_wav_16k(args[0])
            model.select_down()
            feeder = asyncio.create_task(self._feed(pcm))
            await feeder
            model.select_up()
            await asyncio.sleep(0.1)
        elif cmd == "wait":
            await asyncio.sleep(int(args[0]) / 1000)
        elif cmd == "expect_screen":
            if model.screen is None or model.screen.type != args[0]:
                raise ScriptError(f"screen is {model.screen.type if model.screen else None}, expected {args[0]}")
        elif cmd == "expect_title":
            want = " ".join(args)
            if model.screen is None or model.screen.title != want:
                raise ScriptError(f"title is {model.screen.title if model.screen else None!r}, expected {want!r}")
        elif cmd == "expect_text_contains":
            want = " ".join(args)
            if model.screen is None or want not in model.screen.body:
                raise ScriptError(f"text does not contain {want!r}")
        elif cmd == "wait_screen":
            timeout = int(args[1]) if len(args) > 1 else 5000
            await _wait(lambda: model.screen is not None and model.screen.type == args[0], timeout, f"screen {args[0]}")
        elif cmd in ("wait_text_contains", "wait_title"):
            timeout = 5000
            words = args
            if len(words) > 1 and words[-1].isdigit():
                timeout, words = int(words[-1]), words[:-1]
            want = " ".join(words)
            if cmd == "wait_title":
                await _wait(lambda: model.screen is not None and model.screen.title == want, timeout, f"title {want!r}")
            else:
                await _wait(lambda: model.screen is not None and want in model.screen.body, timeout, f"text {want!r}")
        elif cmd == "wait_audio_done":
            timeout = int(args[0]) if args else 10000
            await _wait(lambda: model.play is not None, min(timeout, 3000), "audio.play")
            await _wait(lambda: model.play is None, timeout, "playback to finish")
        elif cmd == "quit":
            return
        else:
            raise ScriptError(f"unknown step {cmd!r}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pocket-sim", description="Simulated pocket device")
    parser.add_argument("uri", nargs="?", default="ws://127.0.0.1:8765")
    parser.add_argument("--dev", default="sim-0001")
    parser.add_argument("--wav", help="microphone audio to feed while push-to-talk is held")
    parser.add_argument("--speaker", action="store_true", help="play received audio through sounddevice")
    parser.add_argument("--out-dir", default="sim_out", help="where received audio is written as WAV")
    parser.add_argument("--tui", action="store_true", help="text renderer instead of a window")
    parser.add_argument("--fast", action="store_true", help="feed microphone audio faster than real time")
    parser.add_argument("--mtu", type=int, help="emulate BLE fragmentation at this MTU")
    parser.add_argument("--rate-kbps", type=float, help="emulated link rate")
    parser.add_argument("--latency", type=float, help="emulated one-way latency in ms")
    parser.add_argument("--jitter", type=float, help="emulated jitter in ms")
    parser.add_argument("--script", help="run these steps instead of interactive input")
    args = parser.parse_args(argv)
    try:
        return asyncio.run(Simulator(args).run())
    except KeyboardInterrupt:
        return 130
    except (ConnectionError, OSError) as exc:
        print(f"cannot connect to {args.uri}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())

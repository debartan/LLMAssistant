"""Robustness soak: an in-process brain plus simulated devices that use it
continuously through a BLE-like link, with optional reconnect storms.

    python tools/soak.py --minutes 20 --devices 3 --storm 15 --latency 80 --jitter 30 --rate-kbps 120
    python tools/soak.py --minutes 5 --real          # faster-whisper + piper from .env

Each device loops: launcher -> chat -> push-to-talk 1.5 s of tone -> wait
for the spoken reply -> back -> pomodoro -> start a preset -> back (confirm)
-> launcher. With ``--storm K`` every device drops its link every K seconds
(staggered) and reconnects with its session token, so the resume path runs
while turns are in flight. Every ``--sample`` seconds the process RSS, the
live asyncio tasks, the session registry and the per-device counters are
recorded; the table is printed at the end and the exit code is non-zero
when tasks or memory grow without bound or any device saw an error or a
timeout.

Needs only the brain and the standard library (psutil is used if present).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import gc
import logging
import os
import statistics
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pocket_brain import apps  # noqa: E402,F401  registers the apps
from pocket_brain.config import Settings, load_dotenv  # noqa: E402
from pocket_brain.protocol import audio as A  # noqa: E402
from pocket_brain.services import build_services  # noqa: E402
from pocket_brain.session import SessionRegistry  # noqa: E402
from pocket_brain.transport.base import LinkClosed  # noqa: E402
from pocket_brain.transport.websocket import WebSocketServer  # noqa: E402
from pocket_sim.audio_io import frames_20ms, tone  # noqa: E402
from pocket_sim.ble_shim import BleShim  # noqa: E402
from pocket_sim.client import SimClient  # noqa: E402

log = logging.getLogger("soak")

LAUNCHER_TITLE = "Apps"


# ------------------------------------------------------------- process

RSS_IS_PEAK = False        # set when only ru_maxrss (the peak) is available


def rss_bytes() -> int:
    """Current resident set size of this process (psutil if present; peak
    RSS where the platform only offers ru_maxrss, see RSS_IS_PEAK)."""
    global RSS_IS_PEAK
    try:
        import psutil  # type: ignore

        return int(psutil.Process().memory_info().rss)
    except ImportError:
        pass
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                        ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                        ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]

        kernel32, psapi = ctypes.windll.kernel32, ctypes.windll.psapi
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        psapi.GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.POINTER(Counters), wintypes.DWORD]
        psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
        counters = Counters()
        counters.cb = ctypes.sizeof(Counters)
        if psapi.GetProcessMemoryInfo(kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
            return int(counters.WorkingSetSize)
        return 0
    try:                                   # Linux: current resident pages, no psutil needed
        with open("/proc/self/statm") as f:
            pages = int(f.read().split()[1])
        return pages * os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError, IndexError, AttributeError):
        pass
    import resource                        # macOS/other POSIX: only the peak is available

    RSS_IS_PEAK = True
    usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return int(usage * (1 if sys.platform == "darwin" else 1024))


# -------------------------------------------------------------- devices

class Dropped(Exception):
    """The link went away under a waiting step (expected during a storm)."""


@dataclass
class Counters:
    cycles: int = 0
    turns: int = 0
    pomodoros: int = 0
    underruns: int = 0
    stale_drops: int = 0
    reconnects: int = 0
    resumed: int = 0
    not_resumed: int = 0
    aborted: int = 0            # cycles cut short by a drop
    timeouts: int = 0
    keepalive_closes: int = 0
    errors: list[str] = field(default_factory=list)


class DeviceRunner:
    def __init__(self, index: int, uri: str, args: argparse.Namespace, speech: bytes | None = None) -> None:
        self.index = index
        self.dev = f"soak-{index + 1:03d}"
        self.uri = uri
        self.args = args
        self.counters = Counters()
        self.client: SimClient | None = None
        self.generation = 0
        self._reconnected = asyncio.Event()
        self.speech = speech or tone(args.speak_s)   # what the device "says" on each push-to-talk
        self.step_times: dict[str, list[float]] = {}

    # -- link

    def _shim(self, link: Any) -> Any:
        a = self.args
        if not (a.mtu or a.rate_kbps or a.latency or a.jitter):
            return link
        # No byte-rate cap unless asked for: the ADPCM-only caps in _caps key
        # off the same flag, so a PCM16 device never meets a 150 kbit/s link.
        return BleShim(link, mtu=a.mtu or 517, rate_kbps=a.rate_kbps or float("inf"), latency_ms=a.latency or 0.0,
                       jitter_ms=a.jitter or 0.0, seed=self.index + 1)

    def _caps(self) -> dict[str, Any] | None:
        """A rate-limited link gets a device that only speaks ADPCM, as the
        BLE firmware will; PCM at 256 kbit/s cannot fit such a link."""
        if self.args.rate_kbps:
            return {"mic": ["adpcm"], "spk": ["adpcm"]}
        return None

    async def connect(self, session: str | None = None) -> SimClient:
        client = SimClient(self.uri, dev=self.dev, session=session, wrap_link=self._shim, caps=self._caps())
        await client.connect()
        welcome = await client.wait_json("welcome", 10.0)
        if session is not None:
            if welcome.get("resumed"):
                self.counters.resumed += 1
            else:
                self.counters.not_resumed += 1
        await client.wait_json("screen.show", 10.0)
        return client

    async def reconnect(self) -> None:
        old = self.client
        if old is None:
            return
        token = old.model.session
        self.generation += 1
        self._reconnected.clear()
        await old.close()
        await asyncio.sleep(0.3)
        self.client = await self.connect(session=token)
        self.counters.reconnects += 1
        self._reconnected.set()

    async def storm(self, period: float, deadline: float) -> None:
        await asyncio.sleep(period * (0.3 + 0.7 * self.index / max(1, self.args.devices)))
        while time.monotonic() < deadline:
            await asyncio.sleep(period)
            if time.monotonic() >= deadline:
                return
            try:
                await self.reconnect()
            except Exception as exc:  # noqa: BLE001
                self.counters.errors.append(f"reconnect: {type(exc).__name__}: {exc}")

    # -- waiting helpers that notice a drop

    async def _wait(self, predicate: Any, timeout: float, what: str) -> None:
        client = self.client
        assert client is not None
        deadline = time.monotonic() + timeout
        while not predicate():
            if client.closed.is_set() or client is not self.client:
                raise Dropped(what)
            if time.monotonic() > deadline:
                raise TimeoutError(what)
            await asyncio.sleep(0.02)

    async def _wait_json(self, t: str, timeout: float, since: int) -> dict[str, Any]:
        client = self.client
        assert client is not None

        def found() -> bool:
            return any(isinstance(m, dict) and m.get("t") == t for m in client.received[since:])

        await self._wait(found, timeout, t)
        return next(m for m in client.received[since:] if isinstance(m, dict) and m.get("t") == t)

    # -- steps

    async def go_home(self) -> None:
        client = self.client
        assert client is not None
        model = client.model
        for _ in range(10):
            if model.popup is not None:
                model.press("select")
            elif model.screen is not None and model.screen.title == LAUNCHER_TITLE:
                return
            elif model.screen is not None:
                model.press("back")
            before = model.current_sid
            with contextlib.suppress(TimeoutError):
                await self._wait(lambda: model.current_sid != before or model.popup is not None, 2.0, "home")
        if model.screen is None or model.screen.title != LAUNCHER_TITLE:
            raise TimeoutError("could not return to the launcher")

    def _select_row(self, item_id: str) -> None:
        client = self.client
        assert client is not None
        screen = client.model.screen
        assert screen is not None
        for i, item in enumerate(screen.items):
            if item.get("id") == item_id:
                client.send_raw({"t": "ev.select", "sid": screen.sid, "idx": i, "id": item_id})
                return
        raise TimeoutError(f"no row {item_id!r} on {screen.title!r}")

    async def chat_turn(self) -> None:
        client = self.client
        assert client is not None
        model = client.model
        mark = client.mark()
        self._select_row("chat")
        await self._wait(lambda: model.screen is not None and model.screen.type == "text", 5.0, "chat screen")
        model.select_down()
        await self._wait(lambda: model.capture is not None, 2.0, "capture start")
        encoder = A.AdpcmEncoder()
        for frame in frames_20ms(self.speech):
            if model.capture is None or client.closed.is_set():
                raise Dropped("capture")
            client.mic_frame(frame, encoder)
            await asyncio.sleep(0.02)
        model.select_up()
        slow = 3.0 if self.args.real else 1.0
        play = await self._wait_json("audio.play", 15.0 * slow, mark)
        await self._wait_json("audio.end", 20.0 * slow, mark)
        await self._wait(lambda: model.play is None, 20.0 * slow, "playback drained")
        reports = [m for m in model.sent_log if isinstance(m, dict) and m.get("t") == "ev.audio"
                   and m.get("stream") == play.get("stream")]
        self.counters.underruns += sum(1 for m in reports if m.get("state") == "underrun")
        if not any(m.get("state") == "done" for m in reports):
            raise TimeoutError("no done report")
        self.counters.turns += 1
        model.press("back")
        await self._wait(lambda: model.screen is not None and model.screen.title == LAUNCHER_TITLE, 5.0, "launcher")

    async def pomodoro_cycle(self) -> None:
        client = self.client
        assert client is not None
        model = client.model
        self._select_row("pomodoro")
        await self._wait(lambda: model.screen is not None and model.screen.title == "Pomodoro"
                         and model.screen.type == "list", 5.0, "pomodoro presets")
        model.press("select")
        await self._wait(lambda: model.screen is not None and model.screen.type == "meter", 5.0, "pomodoro meter")
        await asyncio.sleep(self.args.pomodoro_s)
        model.press("back")
        await self._wait(lambda: model.popup is not None, 5.0, "leave popup")
        model.press("select")
        await self._wait(lambda: model.screen is not None and model.screen.type == "list", 5.0, "presets again")
        model.press("back")
        await self._wait(lambda: model.screen is not None and model.screen.title == LAUNCHER_TITLE, 5.0, "launcher")
        self.counters.pomodoros += 1

    async def cycle(self) -> None:
        client = self.client
        assert client is not None
        client.received.clear()
        client.received_at.clear()
        client.model.sent_log.clear()
        await self._timed("home", self.go_home())
        await self._timed("chat", self.chat_turn())
        await self._timed("pomodoro", self.pomodoro_cycle())
        self.counters.cycles += 1
        self.counters.stale_drops = client.model.stale_updates

    async def _timed(self, what: str, step: Any) -> None:
        t0 = time.monotonic()
        try:
            await step
        finally:
            took = time.monotonic() - t0
            self.step_times.setdefault(what, []).append(took)
            if took > self.args.slow_step:
                log.info("%s: %s took %.1f s", self.dev, what, took)

    async def run(self, deadline: float) -> None:
        self.client = await self.connect()
        self._reconnected.set()
        while time.monotonic() < deadline:
            client = self.client
            try:
                await self.cycle()
            except Dropped:
                self.counters.aborted += 1
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._wait_reconnected(client), 30.0)
            except (LinkClosed, ConnectionError) as exc:
                if self.client is not client:
                    self.counters.aborted += 1
                else:
                    self.counters.errors.append(f"link: {type(exc).__name__}: {exc}")
                    await asyncio.sleep(1.0)
            except TimeoutError as exc:
                if self.client is not client or client.closed.is_set():
                    self.counters.aborted += 1          # the storm cut the step short
                else:
                    self.counters.timeouts += 1
                    self.counters.errors.append(f"timeout: {exc}")
                    await asyncio.sleep(0.5)
            except Exception as exc:  # noqa: BLE001
                self.counters.errors.append(f"{type(exc).__name__}: {exc}")
                await asyncio.sleep(1.0)
            if client.model.closed_reason == "keepalive":
                self.counters.keepalive_closes += 1
                client.model.closed_reason = None
        if self.client is not None:
            await self.client.close()

    async def _wait_reconnected(self, old: SimClient) -> None:
        while self.client is old or not self._reconnected.is_set():
            await asyncio.sleep(0.05)


# --------------------------------------------------------------- samples

@dataclass
class Sample:
    t_s: float
    rss_mb: float
    tasks: int
    sessions: int
    expiring: int
    app_tasks: int
    cycles: int
    turns: int
    underruns: int
    reconnects: int
    aborted: int
    errors: int


def fmt_row(s: Sample) -> str:
    return (f"{s.t_s:7.0f} {s.rss_mb:8.1f} {s.tasks:6d} {s.sessions:5d} {s.expiring:5d} {s.app_tasks:6d} "
            f"{s.cycles:7d} {s.turns:6d} {s.underruns:5d} {s.reconnects:6d} {s.aborted:5d} {s.errors:5d}")


HEADER = ("      s   rss_MB  tasks  sess  expr  app_t  cycles  turns  undr  reconn abort  errs")


def verdict(samples: list[Sample], runners: list[DeviceRunner]) -> list[str]:
    problems: list[str] = []
    if len(samples) >= 4:
        head = samples[1:1 + max(1, len(samples) // 4)]
        tail = samples[-max(1, len(samples) // 4):]
        tasks_growth = statistics.mean(s.tasks for s in tail) - statistics.mean(s.tasks for s in head)
        rss_growth = statistics.mean(s.rss_mb for s in tail) - statistics.mean(s.rss_mb for s in head)
        if tasks_growth > 8:
            problems.append(f"asyncio tasks grew by {tasks_growth:.0f}")
        if rss_growth > 64:
            problems.append(f"RSS grew by {rss_growth:.0f} MB")
    for r in runners:
        c = r.counters
        if c.errors:
            problems.append(f"{r.dev}: {len(c.errors)} errors ({c.timeouts} timeouts), first: {c.errors[0]}")
        if c.keepalive_closes:
            problems.append(f"{r.dev}: {c.keepalive_closes} keepalive closes")
        if c.not_resumed:
            problems.append(f"{r.dev}: {c.not_resumed} reconnects were not resumed")
        if c.cycles == 0:
            problems.append(f"{r.dev}: completed no cycle")
    return problems


# ------------------------------------------------------------------ main

def build_settings(args: argparse.Namespace) -> Settings:
    if args.real:
        load_dotenv(args.env)
        settings = Settings()
        if settings.stt_provider in ("none", ""):
            settings.stt_provider = "local"
        if settings.tts_provider in ("none", ""):
            settings.tts_provider = "piper"
    else:
        settings = Settings()
        settings.llm_provider = "echo"
        settings.stt_provider = "scripted"
        settings.tts_provider = "silence"
    settings.host = "127.0.0.1"
    settings.port = 0
    settings.notes_dir = str(Path(args.out_dir) / "notes")
    settings.turn_log = args.verbose
    return settings


async def question_audio(services: Any, text: str) -> bytes:
    """With real providers the devices must say something the recogniser
    understands: the brain's own voice reads the question."""
    pcm = b"".join([chunk async for chunk in services.tts.synthesize(text)])
    silence = b"\x00" * (16000 * 2 * 300 // 1000)
    return silence + pcm + silence


async def soak(args: argparse.Namespace) -> int:
    settings = build_settings(args)
    services = build_services(settings)
    registry = SessionRegistry(services, keep_s=args.keep_s)
    speech = await question_audio(services, args.question) if args.real else None
    if speech is not None:
        print(f"devices say {args.question!r}: {len(speech) / 32000:.1f} s of {services.tts.name} speech")
    samples: list[Sample] = []
    runners: list[DeviceRunner] = []
    start = time.monotonic()
    deadline = start + args.minutes * 60

    async with WebSocketServer(registry.handle, settings.host, settings.port) as server:
        uri = f"ws://127.0.0.1:{server.port}"
        print(f"brain on {uri}: llm={services.llm.name} stt={services.stt.name} tts={services.tts.name}; "
              f"{args.devices} devices, {args.minutes} min, storm every {args.storm or 'never'} s, "
              f"link mtu={args.mtu or '-'} rate={args.rate_kbps or '-'} kbps latency={args.latency or 0} ms "
              f"jitter={args.jitter or 0} ms")
        runners = [DeviceRunner(i, uri, args, speech) for i in range(args.devices)]
        tasks = [asyncio.create_task(r.run(deadline)) for r in runners]
        if args.storm:
            tasks += [asyncio.create_task(r.storm(args.storm, deadline)) for r in runners]

        def take_sample() -> Sample:
            gc.collect()
            app_tasks = sum(s.live_tasks for s in registry.sessions.values())
            s = Sample(
                t_s=time.monotonic() - start, rss_mb=rss_bytes() / (1024 * 1024), tasks=len(asyncio.all_tasks()),
                sessions=len(registry.sessions), expiring=registry.expiring, app_tasks=app_tasks,
                cycles=sum(r.counters.cycles for r in runners), turns=sum(r.counters.turns for r in runners),
                underruns=sum(r.counters.underruns for r in runners),
                reconnects=sum(r.counters.reconnects for r in runners),
                aborted=sum(r.counters.aborted for r in runners),
                errors=sum(len(r.counters.errors) for r in runners),   # timeouts are already in errors
            )
            samples.append(s)
            return s

        print(HEADER)
        print(fmt_row(take_sample()))
        if RSS_IS_PEAK:
            print("note: rss_MB is peak RSS (ru_maxrss) on this platform; install psutil for the current value")
        while time.monotonic() < deadline:
            await asyncio.sleep(min(args.sample, max(0.0, deadline - time.monotonic())))
            print(fmt_row(take_sample()), flush=True)
        await asyncio.gather(*tasks, return_exceptions=True)
        await registry.shutdown()
        await services.close()                     # the pre-spawned piper would otherwise outlive the loop
        await asyncio.sleep(0.2)
        print(fmt_row(take_sample()))

    print()
    for r in runners:
        c = r.counters
        print(f"{r.dev}: cycles={c.cycles} turns={c.turns} pomodoros={c.pomodoros} underruns={c.underruns} "
              f"stale_drops={c.stale_drops} reconnects={c.reconnects} resumed={c.resumed}/{c.resumed + c.not_resumed} "
              f"aborted={c.aborted} timeouts={c.timeouts} keepalive_closes={c.keepalive_closes} errors={len(c.errors)}")
        for e in c.errors[:5]:
            print(f"    {e}")
        steps = ", ".join(f"{k} p50={statistics.median(v):.1f}s max={max(v):.1f}s" for k, v in r.step_times.items())
        if steps:
            print(f"    steps: {steps}")
    problems = verdict(samples, runners)
    if problems:
        print("\nFAIL")
        for p in problems:
            print(f"  {p}")
        return 1
    print("\nPASS: no growth, no errors")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Brain robustness soak")
    parser.add_argument("--minutes", type=float, default=20.0)
    parser.add_argument("--devices", type=int, default=3)
    parser.add_argument("--storm", type=float, default=0.0, help="drop and resume every device every N seconds")
    parser.add_argument("--mtu", type=int, default=0)
    parser.add_argument("--rate-kbps", type=float, default=0.0)
    parser.add_argument("--latency", type=float, default=0.0)
    parser.add_argument("--jitter", type=float, default=0.0)
    parser.add_argument("--sample", type=float, default=30.0, help="seconds between samples")
    parser.add_argument("--speak-s", type=float, default=1.5, help="seconds of tone per push-to-talk")
    parser.add_argument("--pomodoro-s", type=float, default=2.5, help="seconds to let the timer run")
    parser.add_argument("--keep-s", type=float, default=600.0, help="session keep time after a disconnect")
    parser.add_argument("--real", action="store_true", help="real speech providers from .env")
    parser.add_argument("--question", default="What time is it", help="what the devices say with --real")
    parser.add_argument("--env", default=".env")
    parser.add_argument("--out-dir", default="soak_out")
    parser.add_argument("--slow-step", type=float, default=6.0, help="log a step slower than this (seconds)")
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args(argv)
    Path(args.out_dir).mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING,
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    if sys.platform == "win32":
        os.environ.setdefault("PYTHONUTF8", "1")
    return asyncio.run(soak(args))


if __name__ == "__main__":
    sys.exit(main())

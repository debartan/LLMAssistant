"""Milestone 4 power acceptance against the real board, unattended.

    python firmware/tools/m4_power_check.py COM6 C:/esp/work/m4_check.log \
        --brain-python brain/.venv/Scripts/python.exe [--soak-min 10] [--no-deep-sleep] [--policy] [--lowpower 30]

Needs pyserial (the ESP-IDF Python environment has it) and, for the soak
and the sleep checks, a brain venv: a brain is started on this machine with
the cheap providers (echo LLM, no STT, silent TTS) so the device connects
over the hotspot and its log can witness what the USB console cannot.

Opening the USB serial port resets the board (the USB Serial/JTAG reset
lines cannot be left alone from pyserial on Windows), so every reopen is a
reboot; the device keeps a three-boot history in NVS and the brain log keeps
the timeline, and the checks read those instead of a live console.

Steps and what passes them:
  boot         the power manager reports its frequencies, timers and boot
  status       `power status` and `power dump` answer; the PMU is present;
               on USB the low-power mode is blocked
  forced       `power dim` / `power off` / `power wake` walk the states and
               the ui reports the wake latency
  timers       with `power timers 5 10 0` the screen dims at ~5 s and turns
               off at ~10 s by itself; `key down` wakes it
  soak         screen off with the brain connected for --soak-min minutes:
               the session stays welcomed, keepalive drops stay 0, the heap
               does not shrink by more than 4 kB
  deep sleep   `power sleep now 20`: the brain sees a clean close, then a
               resumed connection ~25 s later; after the reopen the boot
               history shows a deep-sleep wake by timer
  policy       (--policy) `power usb-ignore on 20` + `power timers 2 3 1`:
               the device goes dark, drops to low power (the console dies),
               deep-sleeps after a minute and comes back by timer; judged
               from the brain log and the boot history
  lowpower     (--lowpower S) `power lowpower test S`: S seconds at 80 MHz
               with light sleep allowed while the brain watches the link,
               then the device restarts itself and reports the outcome

The device's timers are restored to 20/60/10 at the end whatever happens.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import serial

HERE = Path(__file__).resolve().parent
BRAIN_DIR = HERE.parents[1] / "brain"


class Dev:
    def __init__(self, port: str, log_path: str) -> None:
        self.port = port
        self.log = open(log_path, "ab", buffering=0)
        self.ser: serial.Serial | None = None
        self.lock = threading.Lock()
        self.lines: list[tuple[float, str]] = []
        self.stop = threading.Event()
        self.reader: threading.Thread | None = None
        self.results: list[tuple[str, bool, str]] = []

    # ---- logging -----------------------------------------------------------
    def note(self, text: str) -> None:
        line = f"[{time.strftime('%H:%M:%S')}] {text}\n"
        self.log.write(line.encode())
        sys.stdout.write(line)
        sys.stdout.flush()

    def result(self, name: str, ok: bool, detail: str) -> None:
        self.results.append((name, ok, detail))
        self.note(f"{'PASS' if ok else 'FAIL'} {name}: {detail}")

    # ---- serial ------------------------------------------------------------
    def open(self) -> None:
        """Opens the port; on this board that is also a hard reset."""
        ser = serial.Serial(self.port, 115200, timeout=0.1)
        ser.dtr = False
        ser.rts = True
        time.sleep(0.1)
        ser.rts = False
        self.ser = ser
        self.note("--- port opened, board reset ---")
        self.stop.clear()
        self.reader = threading.Thread(target=self._pump, daemon=True)
        self.reader.start()

    def close(self) -> None:
        self.stop.set()
        if self.reader:
            self.reader.join(timeout=1.0)
        if self.ser:
            self.ser.close()
            self.ser = None

    def reopen(self, attempts: int = 12) -> bool:
        for attempt in range(attempts):
            try:
                self.open()
                return True
            except (serial.SerialException, OSError) as e:
                self.note(f"reopen attempt {attempt + 1}: {e}")
                time.sleep(2.0)
        return False

    def _pump(self) -> None:
        buf = b""
        while not self.stop.is_set():
            try:
                chunk = self.ser.read(4096) if self.ser else b""
            except (serial.SerialException, OSError) as e:
                self.note(f"serial read error: {e}")
                time.sleep(0.5)
                continue
            if not chunk:
                continue
            buf += chunk
            while b"\n" in buf:
                raw, buf = buf.split(b"\n", 1)
                text = raw.rstrip(b"\r").decode("utf-8", "replace")
                text = re.sub(r"\x1b\[[0-9;]*m", "", text)
                with self.lock:
                    self.lines.append((time.time(), text))
                self.log.write(f"[{time.strftime('%H:%M:%S')}] dev| {text}\n".encode())

    def send(self, cmd: str, settle: float = 0.6) -> None:
        self.log.write(f"[{time.strftime('%H:%M:%S')}] >>> {cmd}\n".encode())
        if self.ser:
            try:
                self.ser.write((cmd + "\n").encode())
            except (serial.SerialException, OSError) as e:
                self.note(f"serial write error: {e}")
        time.sleep(settle)

    def mark(self) -> int:
        with self.lock:
            return len(self.lines)

    def since(self, mark: int) -> list[str]:
        with self.lock:
            return [t for _, t in self.lines[mark:]]

    def wait_for(self, pattern: str, timeout: float, mark: int | None = None) -> str | None:
        rx = re.compile(pattern)
        start = mark if mark is not None else 0
        t_end = time.time() + timeout
        while time.time() < t_end:
            with self.lock:
                for _, t in self.lines[start:]:
                    if rx.search(t):
                        return t
                start = len(self.lines)
            time.sleep(0.1)
        return None

    def find(self, pattern: str, mark: int) -> str | None:
        rx = re.compile(pattern)
        for t in self.since(mark):
            if rx.search(t):
                return t
        return None

    def find_all(self, pattern: str, mark: int) -> list[str]:
        rx = re.compile(pattern)
        return [t for t in self.since(mark) if rx.search(t)]

    def wait_ready(self, timeout: float = 25.0, mark: int | None = None) -> bool:
        """Wait for the ui to come up; pass a mark taken before a reset so an
        earlier boot's line does not satisfy the wait."""
        if mark is None:
            return self.wait_for(r"main: ready at", timeout) is not None
        return self.wait_for(r"main: ready at", timeout, mark) is not None


def heap_free(dev: Dev) -> int | None:
    m = dev.mark()
    dev.send("heap", 0.8)
    line = dev.find(r"internal: free (\d+)", m)
    return int(re.search(r"free (\d+)", line).group(1)) if line else None


def session_fields(dev: Dev) -> dict[str, str]:
    m = dev.mark()
    dev.send("session dump", 1.0)
    out: dict[str, str] = {}
    for t in dev.since(m):
        for key, rx in (("welcomed", r"welcomed (yes|no)"), ("keepalive_drops", r"keepalive drops (\d+)"),
                        ("pings", r"pings (\d+)"), ("resumes", r"resumes (\d+)"), ("welcomes", r"welcomes (\d+)")):
            mm = re.search(rx, t)
            if mm:
                out[key] = mm.group(1)
    return out


def wake_to_active(dev: Dev) -> bool:
    m = dev.mark()
    dev.send("power wake", 1.0)
    dev.send("power status", 1.0)
    st = dev.find(r"^power: active", m)
    return st is not None


class BrainLog:
    def __init__(self, path: str) -> None:
        self.path = path

    def lines(self) -> list[str]:
        try:
            return Path(self.path).read_text(encoding="utf-8", errors="replace").splitlines()
        except FileNotFoundError:
            return []

    def mark(self) -> int:
        return len(self.lines())

    def since(self, mark: int) -> list[str]:
        return self.lines()[mark:]

    def wait_for(self, pattern: str, timeout: float, mark: int) -> str | None:
        rx = re.compile(pattern)
        t_end = time.time() + timeout
        while time.time() < t_end:
            for t in self.since(mark):
                if rx.search(t):
                    return t
            time.sleep(0.5)
        return None


def start_brain(python: str, log_path: str) -> subprocess.Popen:
    env = dict(os.environ)
    env.update({"LLM_PROVIDER": "echo", "STT_PROVIDER": "none", "TTS_PROVIDER": "silence", "TURN_LOG": "1",
                "PYTHONUNBUFFERED": "1"})
    log = open(log_path, "ab", buffering=0)
    return subprocess.Popen([python, "-m", "pocket_brain.main", "serve", "--env", os.devnull], cwd=str(BRAIN_DIR),
                            env=env, stdout=log, stderr=subprocess.STDOUT)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("port")
    ap.add_argument("log")
    ap.add_argument("--brain-python", default="", help="interpreter with the brain installed; empty = no brain")
    ap.add_argument("--soak-min", type=float, default=10.0)
    ap.add_argument("--no-deep-sleep", action="store_true")
    ap.add_argument("--no-timers", action="store_true")
    ap.add_argument("--policy", action="store_true", help="also run the usb-ignore deep-sleep policy check")
    ap.add_argument("--lowpower", type=int, default=0, help="also run `power lowpower test S` for S seconds")
    args = ap.parse_args()

    dev = Dev(args.port, args.log)
    brain = None
    blog = BrainLog(args.log.replace(".log", "_brain.log"))
    if args.brain_python:
        brain = start_brain(args.brain_python, blog.path)
        dev.note(f"brain started (pid {brain.pid})")
        time.sleep(2.0)

    heap0 = None
    try:
        # ---- boot ----------------------------------------------------------
        dev.open()
        pm = dev.wait_for(r"pm: \d+/\d+ MHz, light sleep", 15.0)
        ready = dev.wait_ready(20.0)
        timers = dev.find(r"power: timers: dim", 0)
        dev.result("boot", pm is not None and ready and timers is not None,
                   f"{pm or 'no pm line'}; {timers or 'no timers line'}; ready {ready}")
        time.sleep(2.0)

        # ---- status ----------------------------------------------------------
        m = dev.mark()
        dev.send("power status", 1.0)
        dev.send("power dump", 1.5)
        status = dev.find(r"^power: ", m)
        battery = dev.find(r"^battery: ", m)
        boots = dev.find(r"^boots: ", m)
        locks = dev.find_all(r"usb_serial_jtag|screen_on", m)
        dev.result("status", status is not None and battery is not None and "PMU absent" not in (battery or "") and
                   "blocked (USB)" in (status or "") and len(locks) >= 3,
                   f"{status}; {battery}; {boots}; lock lines {len(locks)}")
        heap0 = heap_free(dev)
        dev.note(f"heap at start: {heap0}")

        # ---- forced states -----------------------------------------------------
        wake_to_active(dev)
        m = dev.mark()
        dev.send("power dim", 1.0)
        dim = dev.find(r"active -> dim", m)
        m2 = dev.mark()
        dev.send("power off", 1.5)
        off = dev.find(r"dim -> screen-off", m2)
        disp_off = dev.find(r"ui: display off", m2)
        still_full = dev.find(r"low power: 80 MHz", m2) is None  # on USB the locks stay
        m3 = dev.mark()
        dev.send("power wake", 1.5)
        wake = dev.find(r"screen-off -> active", m3)
        disp_on = dev.find(r"display on, brightness \d+, (\d+) ms after the wake request", m3)
        latency = int(re.search(r"(\d+) ms after", disp_on).group(1)) if disp_on else -1
        dev.result("forced", all([dim, off, disp_off, wake, disp_on]) and still_full and 0 <= latency <= 300,
                   f"dim {bool(dim)}, off {bool(off)}, display off {bool(disp_off)}, full speed kept on USB "
                   f"{still_full}, wake {bool(wake)}, display on after {latency} ms")

        # ---- timers --------------------------------------------------------------
        if not args.no_timers:
            dev.send("power timers 5 10 0", 0.5)
            m = dev.mark()
            dev.send("power wake", 0.3)  # restart the idle clock
            t0 = time.time()
            dim = dev.wait_for(r"active -> dim after (\d+) ms", 9.0, m)
            t_dim = time.time() - t0
            off = dev.wait_for(r"dim -> screen-off after (\d+) ms", 9.0, m)
            t_off = time.time() - t0
            m2 = dev.mark()
            dev.send("key down", 1.5)
            woke = dev.find(r"screen-off -> active", m2)
            disp_on = dev.find(r"display on, brightness \d+, (\d+) ms after", m2)
            lat2 = int(re.search(r"(\d+) ms after", disp_on).group(1)) if disp_on else -1
            ok = dim is not None and off is not None and 4.0 <= t_dim <= 7.5 and 9.0 <= t_off <= 12.5 and woke is not None
            dev.result("timers", ok, f"dim at {t_dim:.1f} s, off at {t_off:.1f} s, key wake {bool(woke)} "
                                     f"(display on after {lat2} ms)")
            dev.send("power timers 20 60 10", 0.5)

        # ---- soak with the brain -----------------------------------------------
        if brain is not None and args.soak_min > 0:
            dev.note("waiting for the brain connection")
            welcomed = False
            for _ in range(30):
                f = session_fields(dev)
                if f.get("welcomed") == "yes":
                    welcomed = True
                    break
                time.sleep(2.0)
            if not welcomed:
                dev.result("soak", False, "the device never connected to the brain (hotspot on? brain reachable?)")
            else:
                f0 = session_fields(dev)
                h0 = heap_free(dev)
                m = dev.mark()
                dev.send("power off", 1.5)
                off = dev.find(r"-> screen-off", m)
                dev.note(f"soak: screen off ({bool(off)}), heap {h0}, {f0}")
                t_end = time.time() + args.soak_min * 60
                worst = ""
                samples = 0
                while time.time() < t_end:
                    time.sleep(min(60.0, max(1.0, t_end - time.time())))
                    f = session_fields(dev)
                    m2 = dev.mark()
                    dev.send("power status", 1.0)
                    st = dev.find(r"^power: ", m2)
                    samples += 1
                    dev.note(f"soak sample {samples}: {f}; {st}")
                    if f.get("welcomed") != "yes":
                        worst = f"not welcomed at sample {samples}"
                    if st and "screen-off" not in st:
                        worst = f"left screen-off at sample {samples}: {st}"
                f1 = session_fields(dev)
                h1 = heap_free(dev)
                m3 = dev.mark()
                dev.send("link stats", 1.5)
                ws = dev.find(r"ws: \d+ connects", m3)
                drops_ok = f1.get("keepalive_drops", "?") == "0"
                heap_ok = h0 is not None and h1 is not None and h0 - h1 <= 4096
                same_conn = f0.get("welcomes") == f1.get("welcomes")
                dev.result("soak", off is not None and not worst and drops_ok and heap_ok and same_conn and
                           f1.get("welcomed") == "yes",
                           f"{args.soak_min:g} min screen off: welcomed {f1.get('welcomed')}, keepalive drops "
                           f"{f1.get('keepalive_drops')}, pings {f0.get('pings')}->{f1.get('pings')}, welcomes "
                           f"{f0.get('welcomes')}->{f1.get('welcomes')}, heap {h0}->{h1}; {ws}; {worst or 'no deviations'}")
                dev.send("power wake", 1.0)

        # ---- deep sleep --------------------------------------------------------
        if not args.no_deep_sleep:
            f0 = session_fields(dev)
            bm = blog.mark()
            m = dev.mark()
            dev.send("power sleep now 20", 2.5)
            prep = dev.find(r"deep sleep now: wake on|deep sleep: preparing", m)
            stopped = dev.find(r"link: stopped for sleep", m)
            dev.note(f"deep sleep announced: {prep}; link stopped: {bool(stopped)}; closing the port")
            dev.close()
            t_sleep = time.time()
            closed = blog.wait_for(r"disconnected|old connection closed|session expired", 10.0, bm) if brain else None
            resumed = blog.wait_for(r"connected from .* resumed=True", 45.0, bm) if brain else None
            t_back = time.time() - t_sleep
            time.sleep(2.0)
            m_boot = dev.mark()
            reopened = dev.reopen()
            hist = None
            if reopened:
                dev.wait_ready(25.0, m_boot)   # the reopen resets the board; wait for *this* boot
                m2 = dev.mark()
                dev.send("power status", 1.5)
                hist = dev.find(r"^boots: ", m2)
            woke_timer = hist is not None and "deep-sleep wake by timer" in hist
            # The wake must come from the 20 s timer that was asked for, not from
            # the RTC timer esp_pm left armed for its light-sleep naps (that woke
            # the chip within a second and still read "by timer").
            back_in_time = brain is None or (resumed is not None and 15.0 <= t_back <= 45.0)
            dev.result("deep sleep", prep is not None and woke_timer and back_in_time and
                       (brain is None or (closed is not None and resumed is not None)),
                       f"announced {bool(prep)}, link stopped {bool(stopped)}; brain saw close {bool(closed)}, resumed "
                       f"connection {bool(resumed)} after {t_back:.0f} s (expected 15-45); history: {hist}; before: {f0}")

        # ---- the policy itself (usb-ignore) ------------------------------------
        if args.policy:
            if dev.ser is None:
                dev.reopen()
                dev.wait_ready(25.0)
            dev.send("power usb-ignore on 20", 0.5)
            dev.send("power timers 2 3 1", 0.5)
            bm = blog.mark()
            m = dev.mark()
            dev.send("power wake", 0.3)
            off = dev.wait_for(r"-> screen-off", 8.0, m)
            low = dev.wait_for(r"low power: 80 MHz", 3.0, m)
            dev.note(f"policy: screen off {bool(off)}, low power {bool(low)}; the console is expected to go quiet now")
            closed = blog.wait_for(r"disconnected|old connection closed", 90.0, bm) if brain else None
            resumed = blog.wait_for(r"connected from .* resumed=True", 60.0, bm) if brain else None
            dev.close()
            time.sleep(3.0)
            m_boot = dev.mark()
            reopened = dev.reopen()
            hist = None
            if reopened:
                dev.wait_ready(25.0, m_boot)   # the reopen resets the board; wait for *this* boot
                m2 = dev.mark()
                dev.send("power status", 1.5)
                hist = dev.find(r"^boots: ", m2)
            dev.result("policy", off is not None and low is not None and hist is not None and
                       "deep-sleep wake by timer" in hist and (brain is None or (closed and resumed)),
                       f"screen off {bool(off)}, low power {bool(low)}, brain saw close {bool(closed)} and resume "
                       f"{bool(resumed)}; history: {hist}")
            dev.send("power usb-ignore off", 0.3)

        # ---- low-power test ------------------------------------------------------
        if args.lowpower > 0:
            if dev.ser is None:
                dev.reopen()
                dev.wait_ready(25.0)
            bm = blog.mark()
            m = dev.mark()
            dev.send(f"power lowpower test {args.lowpower}", 1.0)
            started = dev.find(r"low-power test: \d+ s at 80 MHz", m)
            dropped = blog.wait_for(r"disconnected|old connection closed", float(args.lowpower) + 5.0, bm) if brain else None
            time.sleep(max(0.0, args.lowpower + 6.0 - (time.time() - 0)) if False else args.lowpower + 6.0)
            dev.close()
            reopened = dev.reopen()
            outcome = None
            if reopened:
                dev.wait_ready(25.0)
                m2 = dev.mark()
                dev.send("power status", 1.5)
                outcome = dev.find(r"^low-power test: ", m2)
            finished = outcome is not None and "last ran" in outcome
            dev.result("lowpower", started is not None and finished,
                       f"started {bool(started)}; brain saw a disconnect during it: {bool(dropped)}; outcome: {outcome}")

        heap1 = heap_free(dev) if dev.ser else None
        dev.note(f"heap at end: {heap1} (start {heap0})")
    finally:
        try:
            if dev.ser is None:
                dev.reopen()
                dev.wait_ready(25.0)
            dev.send("power usb-ignore off", 0.3)
            dev.send("power timers 20 60 10", 0.5)
            dev.note("timers restored to 20/60/10")
        except Exception as e:  # noqa: BLE001
            dev.note(f"could not restore the timers: {e}")
        dev.close()
        if brain is not None:
            brain.terminate()
            try:
                brain.wait(timeout=5)
            except subprocess.TimeoutExpired:
                brain.kill()

    failed = [r for r in dev.results if not r[1]]
    dev.note(f"{len(dev.results) - len(failed)}/{len(dev.results)} checks passed")
    for name, ok, detail in dev.results:
        print(f"  {'PASS' if ok else 'FAIL'} {name}: {detail}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

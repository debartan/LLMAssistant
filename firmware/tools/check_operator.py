"""Run the brain's device_check.py against the real device and play the
operator: every ">> ON THE DEVICE:" prompt is answered by injecting the
corresponding keys over the USB console (`key down`, `key select`, ...),
so the whole acceptance table runs unattended. The serial traffic and the
checker's output both go to the log file.

    python firmware/tools/check_operator.py COM6 C:/esp/work/m2_check.log \
        --python brain/.venv/Scripts/python.exe [--timeout 60] [--skip mic]

Needs pyserial (the ESP-IDF Python environment has it) and a brain venv
for device_check.py. Opening the port resets the board, which is wanted:
the checker is listening before the device boots and connects.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import threading
import time
from pathlib import Path

import serial

HERE = Path(__file__).resolve().parent
CHECK = HERE.parents[1] / "brain" / "tools" / "device_check.py"

# Prompt text (prefix match) -> console commands to send.
ACTIONS = [
    ("move the cursor to 'Second row' and press SELECT", ["key down", "key select"]),
    ("the cursor should now sit on 'Third row *'", ["key select"]),
    ("press BACK", ["key back"]),
    ("the text should have scrolled to 'Line 29'; press SELECT", ["key select"]),
    ("hold SELECT for a long press", ["key long"]),
    ("press UP, then DOWN", ["key up", "key down"]),
    ("the bar should be full; press SELECT", ["key select"]),
    ("you should see the last lines ending in 'line 8 replaced'", ["key back"]),
    ("choose OK on the popup", ["key select"]),
    ("choose Cancel", ["key down", "key select"]),
    ("do nothing; the toast should vanish by itself", []),
    ("the popup should be gone; press BACK", ["key back"]),
]


class Operator:
    def __init__(self, port: str, log_path: str) -> None:
        self.log = open(log_path, "ab", buffering=0)
        self.ser = serial.Serial(port, 115200, timeout=0.1)
        self.ser.dtr = False
        self.ser.rts = False
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.serial_lines = 0

    def note(self, text: str) -> None:
        line = f"[{time.strftime('%H:%M:%S')}] {text}\n"
        self.log.write(line.encode())
        sys.stdout.write(line)
        sys.stdout.flush()

    def reset_board(self) -> None:
        self.ser.rts = True
        time.sleep(0.1)
        self.ser.rts = False
        self.note("--- board reset ---")

    def pump_serial(self) -> None:
        buf = b""
        while not self.stop.is_set():
            chunk = self.ser.read(4096)
            if not chunk:
                continue
            buf += chunk
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                self.serial_lines += 1
                self.log.write(f"[{time.strftime('%H:%M:%S')}] dev| ".encode() + line.rstrip(b"\r") + b"\n")
        if buf:
            self.log.write(buf + b"\n")

    def send(self, cmd: str) -> None:
        with self.lock:
            self.log.write(f"[{time.strftime('%H:%M:%S')}] >>> {cmd}\n".encode())
            self.ser.write((cmd + "\n").encode())
        time.sleep(0.35)

    def act(self, prompt: str) -> None:
        for prefix, cmds in ACTIONS:
            if prompt.startswith(prefix):
                time.sleep(0.6)  # let the screen arrive and settle
                for c in cmds:
                    self.send(c)
                return
        self.note(f"!! no action for prompt: {prompt}")

    def close(self) -> None:
        self.stop.set()
        time.sleep(0.3)
        self.ser.close()
        self.log.close()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("port")
    ap.add_argument("log")
    ap.add_argument("--python", default=sys.executable, help="interpreter with the brain installed")
    ap.add_argument("--timeout", default="60")
    ap.add_argument("--skip", default="")
    ap.add_argument("--port-ws", default="8765")
    ap.add_argument("--boot-wait", type=float, default=0.0, help="seconds to wait after reset before the checker starts")
    ap.add_argument("--settle", type=float, default=8.0, help="seconds of serial log to keep after the checker exits")
    args = ap.parse_args()

    op = Operator(args.port, args.log)
    reader = threading.Thread(target=op.pump_serial, daemon=True)
    reader.start()

    cmd = [args.python, "-u", str(CHECK), "--timeout", args.timeout, "--port", args.port_ws]
    if args.skip:
        cmd += ["--skip", args.skip]
    op.note(f"starting checker: {' '.join(cmd)}")
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1,
                            cwd=str(CHECK.parents[1]))
    time.sleep(1.5)  # the checker is listening
    op.reset_board()
    if args.boot_wait:
        time.sleep(args.boot_wait)

    summary: list[str] = []
    assert proc.stdout is not None
    for line in proc.stdout:
        line = line.rstrip("\n")
        op.note("chk| " + line)
        if line.startswith(">> ON THE DEVICE: "):
            threading.Thread(target=op.act, args=(line[len(">> ON THE DEVICE: "):],), daemon=True).start()
        if line.startswith(("PASS", "FAIL")) or "checks passed" in line:
            summary.append(line)
    rc = proc.wait()
    time.sleep(1.0)
    for c in ("link stats", "session dump", "audio"):   # device-side counters into the log
        op.send(c)
        time.sleep(0.6)
    time.sleep(args.settle)
    op.note(f"checker exit {rc}; {op.serial_lines} serial lines logged")
    op.close()
    print("\n".join(summary))
    return rc


if __name__ == "__main__":
    sys.exit(main())

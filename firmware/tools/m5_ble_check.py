"""Milestone 5 (BLE) acceptance against the real board, unattended.

    brain/.venv/Scripts/python firmware/tools/m5_ble_check.py COM6 C:/esp/work/m5_check.log
        [--name pocket] [--timeout 90] [--skip ids] [--reuse-bond] [--keep-ble]

Runs under the brain's venv: it needs pyserial, bleak and the WinRT
projection that bleak installs (Windows only). Steps:

  1. open the console (the board resets), wait for the ui, `transport ble`,
     `reboot`, wait for "advertising as"
  2. pair from this computer. bleak only knows "just works" pairing, so the
     passkey ceremony is driven here through WinRT custom pairing
     (ProvidePin): the 6-digit code the device shows is read from its console
     log ("pairing: passkey NNNNNN") and typed in for it. Unless --reuse-bond,
     both sides forget their bonds first so the full ceremony is exercised.
  3. run brain/tools/device_check.py --ble (this computer is the central) and
     play the operator over the console, like check_operator.py does for Wi-Fi
  4. collect `ble status`, `link stats`, `heap`, `session dump` into the log
  5. unless --keep-ble: `transport ws`, `reboot`, so the device is back on Wi-Fi

Opening the USB serial port resets the board; a reboot can make Windows drop
the port for a moment, in which case it is reopened (another reset, into the
saved transport, which is what we want anyway).
"""
from __future__ import annotations

import argparse
import asyncio
import os
import re
import subprocess
import sys
import threading
import time

import serial  # pyserial

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from check_operator import ACTIONS  # noqa: E402  (prompt -> console keys)

ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
BRAIN = os.path.join(ROOT, "brain")
CHECK = os.path.join(BRAIN, "tools", "device_check.py")
SERVICE_UUID = "b5a3f0a0-7d2e-4c93-9a41-3e1f6d2c8b10"
PASSKEY_RE = re.compile(r"pairing: passkey (\d{6})")


class Console:
    """The device's USB console: logs every line, answers `wait_for`, sends
    commands, and survives the port vanishing across a reboot."""

    def __init__(self, port: str, log_path: str) -> None:
        self.port = port
        self.log = open(log_path, "ab", buffering=0)
        self.ser: serial.Serial | None = None
        self.lock = threading.Lock()
        self.lines: list[tuple[float, str]] = []
        self.stop = threading.Event()
        self.reopens = 0
        self.passkeys: list[tuple[float, str]] = []
        self._open()
        threading.Thread(target=self._pump, daemon=True).start()

    def _open(self) -> None:
        s = serial.Serial(self.port, 115200, timeout=0.1)
        s.dtr = False
        s.rts = False
        self.ser = s

    def note(self, text: str) -> None:
        line = f"[{time.strftime('%H:%M:%S')}] {text}\n"
        self.log.write(line.encode())
        sys.stdout.write(line)
        sys.stdout.flush()

    def _pump(self) -> None:
        buf = b""
        while not self.stop.is_set():
            try:
                chunk = self.ser.read(4096) if self.ser else b""
            except Exception as exc:                     # the port went away (reboot): reopen = reset
                self.note(f"serial: {type(exc).__name__}: {exc}; reopening in 2 s")
                try:
                    if self.ser:
                        self.ser.close()
                except Exception:
                    pass
                self.ser = None
                time.sleep(2.0)
                try:
                    self._open()
                    self.reopens += 1
                    self.note("serial: reopened (board reset)")
                except Exception as exc2:
                    self.note(f"serial: reopen failed: {exc2}")
                    time.sleep(1.0)
                continue
            if not chunk:
                continue
            buf += chunk
            while b"\n" in buf:
                raw, buf = buf.split(b"\n", 1)
                text = raw.rstrip(b"\r").decode("utf-8", "replace")
                now = time.monotonic()
                with self.lock:
                    self.lines.append((now, text))
                    m = PASSKEY_RE.search(text)
                    if m:
                        self.passkeys.append((now, m.group(1)))
                self.log.write(f"[{time.strftime('%H:%M:%S')}] dev| ".encode() + raw.rstrip(b"\r") + b"\n")

    def send(self, cmd: str, settle: float = 0.35) -> None:
        with self.lock:
            self.log.write(f"[{time.strftime('%H:%M:%S')}] >>> {cmd}\n".encode())
        try:
            if self.ser:
                self.ser.write((cmd + "\n").encode())
        except Exception as exc:
            self.note(f"serial write failed: {exc}")
        time.sleep(settle)

    def wait_for(self, pattern: str, timeout: float, since: float | None = None) -> re.Match[str] | None:
        rx = re.compile(pattern)
        since = time.monotonic() if since is None else since
        deadline = time.monotonic() + timeout
        seen = 0
        while time.monotonic() < deadline:
            with self.lock:
                new = self.lines[seen:]
                seen = len(self.lines)
            for at, text in new:
                if at >= since and rx.search(text):
                    return rx.search(text)
            time.sleep(0.05)
        return None

    def lines_since(self, since: float, pattern: str | None = None) -> list[str]:
        rx = re.compile(pattern) if pattern else None
        with self.lock:
            return [t for at, t in self.lines if at >= since and (rx is None or rx.search(t))]

    def act(self, prompt: str) -> None:
        for prefix, cmds in ACTIONS:
            if prompt.startswith(prefix):
                time.sleep(0.6)
                for c in cmds:
                    self.send(c)
                return
        self.note(f"!! no action for prompt: {prompt}")

    def close(self) -> None:
        self.stop.set()
        time.sleep(0.3)
        try:
            if self.ser:
                self.ser.close()
        except Exception:
            pass
        self.log.close()


# ------------------------------------------------------------------ pairing

async def find_device(name: str | None, scan_s: float):
    from bleak import BleakScanner

    def match(d, ad) -> bool:
        uuids = [u.lower() for u in (ad.service_uuids or [])]
        if SERVICE_UUID in uuids:
            return not name or (d.name or "").lower().startswith(name.lower())
        return bool(name) and (d.name or "").lower().startswith(name.lower())

    return await BleakScanner.find_device_by_filter(match, timeout=scan_s)


async def windows_pair(console: Console, address: str, *, forget_first: bool, timeout_s: float = 45.0) -> str:
    """WinRT custom pairing with the passkey typed in from the device's console
    log. Returns a one-line result for the summary; raises on failure."""
    from winrt.windows.devices.bluetooth import BluetoothLEDevice
    from winrt.windows.devices.enumeration import (DeviceInformation, DevicePairingKinds,
                                                   DevicePairingProtectionLevel, DevicePairingResultStatus)

    addr_int = int(address.replace(":", "").replace("-", ""), 16)
    dev = await BluetoothLEDevice.from_bluetooth_address_async(addr_int)
    if dev is None:
        raise RuntimeError(f"Windows cannot open BLE device {address}")
    info = await DeviceInformation.create_from_id_async(dev.device_information.id)
    pairing = info.pairing
    if pairing.is_paired:
        if not forget_first:
            return f"already paired on Windows with {address} (bond reused)"
        res = await pairing.unpair_async()
        console.note(f"windows: unpaired first ({res.status.name})")
        info = await DeviceInformation.create_from_id_async(dev.device_information.id)
        pairing = info.pairing
    if not pairing.can_pair:
        raise RuntimeError("Windows says the device cannot be paired")

    started = time.monotonic()
    typed: dict[str, str] = {}

    def handler(sender, args) -> None:
        kind = args.pairing_kind
        if kind == DevicePairingKinds.PROVIDE_PIN:
            deferral = args.get_deferral()

            def worker() -> None:
                pin = None
                deadline = time.monotonic() + 30.0
                while time.monotonic() < deadline:
                    with console.lock:
                        fresh = [p for at, p in console.passkeys if at >= started - 0.5]
                    if fresh:
                        pin = fresh[-1]
                        break
                    time.sleep(0.1)
                if pin:
                    typed["pin"] = pin
                    args.accept_with_pin(pin)
                else:
                    console.note("pairing: the device never showed a passkey; rejecting")
                deferral.complete()

            threading.Thread(target=worker, daemon=True).start()
        elif kind in (DevicePairingKinds.CONFIRM_ONLY, DevicePairingKinds.CONFIRM_PIN_MATCH):
            typed["confirm"] = str(getattr(args, "pin", "") or "")
            args.accept()
        else:
            console.note(f"pairing: unexpected ceremony {kind}")

    custom = pairing.custom
    token = custom.add_pairing_requested(handler)
    try:
        try:
            kinds = DevicePairingKinds.PROVIDE_PIN | DevicePairingKinds.CONFIRM_ONLY
        except TypeError:
            kinds = DevicePairingKinds.PROVIDE_PIN
        result = await asyncio.wait_for(
            custom.pair_with_protection_level_async(kinds, DevicePairingProtectionLevel.ENCRYPTION_AND_AUTHENTICATION),
            timeout_s)
    finally:
        custom.remove_pairing_requested(token)
    status = result.status
    took = time.monotonic() - started
    if status not in (DevicePairingResultStatus.PAIRED, DevicePairingResultStatus.ALREADY_PAIRED):
        raise RuntimeError(f"pairing failed: {status.name} after {took:.1f} s (typed {typed})")
    # result.protection_level_used is unreliable until the DeviceInformation is re-read (bleak notes the same)
    info = await DeviceInformation.create_from_id_async(dev.device_information.id)
    level = getattr(info.pairing, "protection_level", None)
    return (f"paired with {address} in {took:.1f} s: {status.name}, protection {getattr(level, 'name', level)}, "
            f"passkey typed {'yes' if 'pin' in typed else 'no'}")


# ------------------------------------------------------------------ main

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("port")
    ap.add_argument("log")
    ap.add_argument("--name", default="pocket", help="the device's BLE name prefix")
    ap.add_argument("--timeout", default="90", help="seconds per checker step")
    ap.add_argument("--skip", default="", help="checker ids to skip (comma-separated)")
    ap.add_argument("--scan", type=float, default=15.0, help="BLE scan timeout in seconds")
    ap.add_argument("--reuse-bond", action="store_true", help="keep existing bonds instead of pairing afresh")
    ap.add_argument("--keep-ble", action="store_true", help="leave the device in BLE mode at the end")
    ap.add_argument("--settle", type=float, default=6.0, help="seconds of console to keep after the checker")
    a = ap.parse_args()

    if sys.platform != "win32":
        print("this acceptance drives Windows pairing; run it on the Windows laptop")
        return 2

    con = Console(a.port, a.log)
    summary: list[str] = []
    rc = 1
    try:
        # 1. BLE mode -------------------------------------------------------
        t0 = time.monotonic()
        if not con.wait_for(r"main: ready at", 40):
            con.note("!! the device did not boot into the ui within 40 s")
            return 2
        time.sleep(0.5)
        con.send("transport ble", 0.6)
        already = con.lines_since(t0, r"transport: ble")
        con.note(f"transport set ({'already ble' if any('ble ' in l or l.endswith('ble') for l in already) else 'saved'})")
        if not a.reuse_bond:
            con.send("ble forget all", 0.6)          # may answer 'no Bluetooth link' before the reboot; harmless
        t1 = time.monotonic()
        con.send("reboot", 0.2)
        m = con.wait_for(r'advertising as "([^"]+)"', 60, since=t1)
        if not m:
            con.note("!! no BLE advertising within 60 s of the reboot")
            summary.append("FAIL  ble: no advertising after reboot")
            return 1
        name = m.group(1)
        boot = con.lines_since(t1, r"main: ready at|host ready|bluetooth|heap")
        for line in boot[:6]:
            con.note("boot| " + line)
        summary.append(f"PASS  ble: advertising as {name!r}")
        if not a.reuse_bond:
            time.sleep(0.5)
            con.send("ble forget all", 0.6)
            con.note("device bonds cleared")

        # 2. pairing --------------------------------------------------------
        async def pair() -> str:
            dev = await find_device(a.name, a.scan)
            if dev is None:
                raise RuntimeError(f"no device named {a.name!r}* advertising the service within {a.scan:.0f} s")
            con.note(f"found {dev.name} at {dev.address}")
            return await windows_pair(con, dev.address, forget_first=not a.reuse_bond)

        t2 = time.monotonic()
        try:
            line = asyncio.run(pair())
            con.note(line)
            summary.append("PASS  " + line)
        except Exception as exc:
            con.note(f"!! pairing: {type(exc).__name__}: {exc}")
            for l in con.lines_since(t2, r"ble|pair|encrypt|bond|security"):
                con.note("dev| " + l)
            summary.append(f"FAIL  pairing: {type(exc).__name__}: {exc}")
            return 1
        enc = con.wait_for(r"link (encrypted|not encrypted)", 15, since=t2)
        if enc:
            con.note("device: " + enc.group(0))
        time.sleep(1.5)                                  # let Windows finish its post-pairing discovery
        con.send("ble status", 0.6)

        # 3. the checker as the central --------------------------------------
        cmd = [sys.executable, "-u", CHECK, "--ble", "--ble-name", a.name, "--ble-scan", str(a.scan),
               "--timeout", a.timeout]
        if a.skip:
            cmd += ["--skip", a.skip]
        con.note("starting checker: " + " ".join(cmd))
        t3 = time.monotonic()
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1, cwd=BRAIN)
        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.rstrip("\n")
            con.note("chk| " + line)
            if line.startswith(">> ON THE DEVICE: "):
                threading.Thread(target=con.act, args=(line[len(">> ON THE DEVICE: "):],), daemon=True).start()
            if line.startswith(("PASS", "FAIL")) or "checks passed" in line:
                summary.append(line)
        rc = proc.wait()
        con.note(f"checker exit {rc}")

        # 4. device-side counters --------------------------------------------
        time.sleep(1.0)
        for c in ("ble status", "link stats", "heap", "session dump"):
            con.send(c, 0.7)
        frag = con.lines_since(t3, r"bad_frag|too_big|rx:|notify|dropping")
        for l in frag[:12]:
            con.note("frag| " + l)
        for l in con.lines_since(t3, r"ble: .*link ups|fragments|buffer wait|mtu|bonded"):
            con.note("stat| " + l)
        time.sleep(a.settle)
        return rc
    finally:
        # 5. back to Wi-Fi ---------------------------------------------------
        if not a.keep_ble:
            t4 = time.monotonic()
            con.send("transport ws", 0.6)
            con.send("reboot", 0.2)
            if con.wait_for(r"main: ready at", 40, since=t4):
                con.note("device back in Wi-Fi mode")
            else:
                con.note("!! no boot seen after switching back to ws (check the port)")
        con.note(f"{len(con.lines)} console lines logged, {con.reopens} port reopens")
        con.close()
        print("\n".join(summary))


if __name__ == "__main__":
    sys.exit(main())

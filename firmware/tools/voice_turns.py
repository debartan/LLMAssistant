"""Drive voice turns on the real device: inject PTT over the console, play the
question through the laptop speakers, collect the device trace + brain log marks.

Usage: python voice_turns.py COM6 LOG --brainlog C:/esp/work/m3_brain.log --wavs q0.wav q1.wav ...
       [--gain 42] [--open-chat] [--play-gain 3.0] [--wait-after 14] [--interrupt-after S]
Opening the port resets the board; the script waits for the link to come up.
"""
import argparse, os, re, subprocess, sys, threading, time
import serial

HERE = os.path.dirname(os.path.abspath(__file__))
BRAIN_PY = os.path.join(HERE, "..", "..", "brain", ".venv", "Scripts", "python.exe")  # has sounddevice
PLAYER = os.path.join(HERE, "play_wav.py")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("port")
    ap.add_argument("outfile")
    ap.add_argument("--brainlog", required=True)
    ap.add_argument("--wavs", nargs="+", required=True)
    ap.add_argument("--gain", type=int, default=0)
    ap.add_argument("--open-chat", action="store_true", help="press select on the launcher first")
    ap.add_argument("--settle", type=float, default=0.4, help="seconds between hold and playback")
    ap.add_argument("--wait-after", type=float, default=14.0, help="seconds to wait for the reply to finish")
    ap.add_argument("--play-gain", type=float, default=3.0)
    ap.add_argument("--link-pattern", default="ws connected|link up [(]mtu",
                    help="console line that means the link is up (default matches Wi-Fi and BLE)")
    ap.add_argument("--interrupt-after", type=float, default=0.0,
                    help="if > 0: start a new PTT this many seconds after release (interruption test), release 2 s later")
    a = ap.parse_args()

    out = open(a.outfile, "ab", buffering=0)
    ser = serial.Serial(a.port, 115200, timeout=0.05)
    ser.dtr = False
    ser.rts = False
    buf = bytearray()
    lock = threading.Lock()
    stop = False

    def reader():
        while not stop:
            c = ser.read(4096)
            if c:
                with lock:
                    buf.extend(c)
                out.write(c)

    th = threading.Thread(target=reader, daemon=True)
    th.start()

    def send(cmd):
        out.write(f"\n[{time.strftime('%H:%M:%S')}] >>> {cmd}\n".encode())
        ser.write((cmd + "\n").encode())

    def wait_for(pattern, timeout):
        t0 = time.time()
        while time.time() - t0 < timeout:
            with lock:
                text = buf.decode("utf-8", "replace")
            m = re.search(pattern, text)
            if m:
                return m
            time.sleep(0.05)
        return None

    def clear():
        with lock:
            buf.clear()

    if not wait_for(a.link_pattern, 60):
        print("device did not connect to the brain")
        sys.exit(2)
    time.sleep(1.5)
    if a.gain:
        send(f"gain {a.gain}")
        time.sleep(0.5)
    if a.open_chat:
        send("key select")
        time.sleep(1.5)
    brain_pos = os.path.getsize(a.brainlog)
    results = []
    for i, wav in enumerate(a.wavs):
        clear()
        before = ""
        send("key hold")
        time.sleep(a.settle)
        subprocess.run([BRAIN_PY, PLAYER, wav, "--gain", str(a.play_gain)], check=False)
        time.sleep(0.35)
        send("key release")
        if a.interrupt_after > 0:
            time.sleep(a.interrupt_after)
            clear()
            send("session dump")
            time.sleep(0.8)
            with lock:
                before = buf.decode("utf-8", "replace")
            send("key hold")
            time.sleep(2.0)
            send("key release")
        time.sleep(a.wait_after)
        clear()
        send("session dump")
        time.sleep(1.0)
        send("audio stats")
        time.sleep(0.8)
        send("link stats")
        time.sleep(0.8)
        with lock:
            text = buf.decode("utf-8", "replace")
        lk = re.search(r"tx: \d+ msgs, \d+ audio, \d+ bytes, (\d+) ring drops, (\d+) send fails, \d+ offline; ring high (\d+) B", text)
        ws = re.search(r"ws: (\d+) connects, \d+ disconnects, (\d+) errors", text)
        linkinfo = f"ring drops {lk.group(1)} send fails {lk.group(2)} ring high {lk.group(3)} B; ws connects {ws.group(1)} errors {ws.group(2)}" if lk and ws else "link ?"
        turn = re.search(r"turn: ptt_start (\d+) ptt_stop (\d+) play_cmd (\d+) first_rx (\d+) play_start (\d+) end (\d+) done (\d+) stopped (\d+)", text)
        mic = re.search(r"mic: first frame at (\d+) ms, (\d+) pre-roll frames", text)
        und = re.search(r"underruns (\d+)", text)
        with open(a.brainlog, encoding="utf-8", errors="replace") as f:
            f.seek(brain_pos)
            new = f.read()
            brain_pos = f.tell()
        tl = [l[-260:] for l in new.splitlines() if "pocket_brain.turns" in l]
        results.append((os.path.basename(wav), turn.groups() if turn else None, mic.groups() if mic else None,
                        und.group(1) if und else "?", tl, linkinfo))
        if before:
            print("--- device state before the interruption ---")
            print("\n".join(l for l in before.splitlines() if l.startswith(("turn:", "playback", "capture"))))
        print(f"turn {i}: {results[-1]}", flush=True)
    stop = True
    time.sleep(0.2)
    ser.close()
    print("\n=== summary (ms relative to ptt_stop on the device clock) ===")
    for name, t, m, u, tl, li in results:
        if t and int(t[1]) == 0:
            print(f"{name}: LOST, capture stopped before release (link dropped during PTT) | {li}")
            continue
        if t:
            ps, pe, pc, fr, pst, en, dn, st = map(int, t)
            d = lambda x: (x - pe) if x else None
            mic = f"first mic frame +{int(m[0]) - ps} ms after ptt_start, {m[1]} pre-roll frames" if m else "mic ?"
            print(f"{name}: hold {pe-ps} ms | play_cmd {d(pc)} | first_rx {d(fr)} | play_start {d(pst)} "
                  f"(rx->start {pst-fr if pst and fr else None}) | end {d(en)} | done {d(dn)} | stopped {d(st)} | underruns {u} | {mic} | {li}")
        else:
            print(f"{name}: no trace; underruns {u} | {li}")
        for l in tl:
            print("   brain:", l)


if __name__ == "__main__":
    main()

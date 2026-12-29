"""Notes recording test on the real device: open Notes from the launcher, start
a new recording, play three sentences through the laptop speakers with pauses,
stop the recording, then collect the device counters and the brain's note.

Usage: python notes_recording.py COM6 LOG --brainlog C:/esp/work/m3_brain.log --wavs q10.wav q11.wav q12.wav
       [--gain 42] [--pause 12] [--play-gain 3.0] [--notes-dir DIR]
"""
import argparse, glob, os, re, subprocess, sys, threading, time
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
    ap.add_argument("--gain", type=int, default=42)
    ap.add_argument("--pause", type=float, default=12.0, help="seconds of silence between sentences")
    ap.add_argument("--lead", type=float, default=6.0, help="seconds of silence before the first sentence")
    ap.add_argument("--play-gain", type=float, default=3.0)
    ap.add_argument("--notes-dir", default=os.path.join(HERE, "..", "..", "brain", "notes"))
    ap.add_argument("--notes-row", type=int, default=0, help="rows to move down before the + New recording row")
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

    threading.Thread(target=reader, daemon=True).start()

    def send(cmd, wait=0.0):
        out.write(f"\n[{time.strftime('%H:%M:%S')}] >>> {cmd}\n".encode())
        ser.write((cmd + "\n").encode())
        if wait:
            time.sleep(wait)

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

    def snapshot():
        with lock:
            return buf.decode("utf-8", "replace")

    if not wait_for(r"ws connected", 30):
        print("device did not connect to the brain")
        sys.exit(2)
    time.sleep(1.5)
    before_notes = set(glob.glob(os.path.join(a.notes_dir, "*")))
    brain_pos = os.path.getsize(a.brainlog)
    send(f"gain {a.gain}", 0.5)
    send("key down", 0.8)            # launcher: Chat -> Notes
    send("key select", 1.5)          # open Notes
    for _ in range(a.notes_row):
        send("key down", 0.5)
    send("key select", 1.5)          # + New recording
    t_start = time.time()
    time.sleep(a.lead)
    marks = []
    for wav in a.wavs:
        marks.append((os.path.basename(wav), round(time.time() - t_start, 1)))
        subprocess.run([BRAIN_PY, PLAYER, wav, "--gain", str(a.play_gain)], check=False)
        time.sleep(a.pause)
    rec_s = time.time() - t_start
    send("key select", 0.5)          # stop recording
    time.sleep(12.0)                 # the brain finishes the transcript and builds the note
    send("session dump", 1.0)
    send("audio stats", 0.8)
    send("link stats", 0.8)
    text = snapshot()
    stop = True
    time.sleep(0.2)
    ser.close()

    print(f"recording ran {rec_s:.1f} s; sentences started at {marks}")
    for key in ("mic:", "capture:", "tx:", "ws:", "stats:", "turn:"):
        for line in text.splitlines():
            if line.startswith(key):
                print("device:", line.strip()[:200])
    with open(a.brainlog, encoding="utf-8", errors="replace") as f:
        f.seek(brain_pos)
        new = f.read()
    interesting = [l for l in new.splitlines()
                   if ("notes" in l.lower() or "mic.start" in l or "mic.stop" in l or "rec." in l
                       or "ERROR" in l or "WARNING" in l or "Traceback" in l) and "BINARY" not in l]
    for l in interesting[:40]:
        print("brain:", l[:220])
    after_notes = set(glob.glob(os.path.join(a.notes_dir, "*"))) - before_notes
    for path in sorted(after_notes):
        print(f"--- note file {path} ---")
        with open(path, encoding="utf-8", errors="replace") as f:
            print(f.read()[:1500])
    if not after_notes:
        print("no new note file in", a.notes_dir)


if __name__ == "__main__":
    main()

"""Play a WAV through a named output device (default: the Realtek speakers),
blocking until done. Usage: play_wav.py file.wav [--device "Speakers (Realtek"] [--gain 1.0]"""
import argparse, sys, wave
import numpy as np
import sounddevice as sd

ap = argparse.ArgumentParser()
ap.add_argument("wav")
ap.add_argument("--device", default="Speakers (Realtek")
ap.add_argument("--gain", type=float, default=1.0)
a = ap.parse_args()

idx = None
for i, d in enumerate(sd.query_devices()):
    if d["max_output_channels"] > 0 and d["name"].startswith(a.device) and sd.query_hostapis(d["hostapi"])["name"] == "MME":
        idx = i
        break
if idx is None:
    print("device not found", file=sys.stderr)
    sys.exit(2)
with wave.open(a.wav, "rb") as w:
    rate = w.getframerate()
    pcm = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float32) / 32768.0
pcm = np.clip(pcm * a.gain, -1.0, 1.0)
sd.play(pcm, samplerate=rate, device=idx, blocking=True)
print(f"played {len(pcm)/rate:.2f} s on {sd.query_devices(idx)['name']}")

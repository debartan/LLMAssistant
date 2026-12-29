"""Time one chat turn end to end against a running brain, from the device's
point of view.

    python tools/turn_timeline.py ws://localhost:8765 --say "What is the capital of France?"
    python tools/turn_timeline.py ws://localhost:8765 --wav question.wav --turns 5
    python tools/turn_timeline.py ws://localhost:8765 --tone 1.5     # no speech (echo brain, STT off)

This tool is the device: it connects through the simulator's DeviceModel,
opens the chat app, holds push-to-talk while feeding the question audio in
real time, releases, and timestamps every message of the reply. ``--say``
renders the question with piper (``PIPER_BIN`` / ``PIPER_MODEL`` from the
environment or ``brain/.env``) so the whole loop runs on real speech.

Marks are milliseconds after the push-to-talk release:

  transcript   text.body carrying the final transcript (speech-to-text tail)
  first_text   first text.append of the reply (first model text on screen)
  audio.play   the reply's playback stream opened
  first_audio  first audio frame of the reply reaches the device
  play_start   the device started playing (preroll_ms buffered, or 150 ms
               after the first frame): what the user would hear first
  audio.end    the brain finished sending audio
  played       the device drained its buffer
  idle         footer back to the push-to-talk hint (turn complete)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pocket_brain.protocol import audio as A  # noqa: E402
from pocket_sim.audio_io import frames_20ms, load_wav_16k, tone  # noqa: E402
from pocket_sim.client import SimClient  # noqa: E402

MARKS = ("first_segment", "transcript", "first_text", "audio.play", "first_audio", "play_start", "audio.end",
         "played", "idle")
BUSY_FOOTERS = ("Listening...", "Thinking...")
TRAILING_SILENCE_MS = 200


def load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip())


async def question_audio(args: argparse.Namespace) -> bytes:
    if args.wav:
        return load_wav_16k(args.wav)
    if args.tone:
        return tone(args.tone)
    from pocket_brain.services.tts import PiperTTS

    bin_path = args.piper or os.environ.get("PIPER_BIN")
    model = args.voice or os.environ.get("PIPER_MODEL")
    if not bin_path or not model:
        raise SystemExit("--say needs piper: pass --piper and --voice or set PIPER_BIN and PIPER_MODEL")
    tts = PiperTTS(bin_path, model, prespawn=False)
    pcm = b"".join([chunk async for chunk in tts.synthesize(args.say)])
    await tts.close()
    return pcm


async def open_chat(client: SimClient, app: str) -> dict[str, Any]:
    await client.wait_json("welcome", 5.0)
    launcher = await client.wait_json("screen.show", 5.0, type="list")
    idx = next((i for i, it in enumerate(launcher["items"]) if it.get("id") == app), None)
    if idx is None:
        raise SystemExit(f"launcher has no {app!r} app: {[it.get('id') for it in launcher['items']]}")
    mark = client.mark()
    client.send_raw({"t": "ev.select", "sid": launcher["sid"], "idx": idx, "id": app})
    screen = await client.wait_json("screen.show", 5.0, since=mark)
    if screen.get("type") != "text" or screen.get("ptt") not in ("hold", "toggle"):
        raise SystemExit(f"{app} did not show a push-to-talk text screen: {screen}")
    return screen


def scan(client: SimClient, mark: int, t_release: float) -> dict[str, Any]:
    """Pull the marks out of everything received since ``mark``."""
    out: dict[str, Any] = {k: None for k in MARKS}
    segments: list[str] = []
    reply: list[str] = []
    trace: list[str] = []
    body_seen = False
    play_stream: int | None = None
    audio_frames = 0
    audio_ms = 0.0
    for i in range(mark, len(client.received)):
        msg = client.received[i]
        at = (client.received_at[i] - t_release) * 1000.0
        if isinstance(msg, bytes):
            header, payload = A.unpack_audio(msg)
            if play_stream is not None and header.stream == play_stream:
                audio_frames += 1
                audio_ms += A.payload_duration_ms(header.fmt, payload)
                if out["first_audio"] is None:
                    out["first_audio"] = at
            continue
        t = msg.get("t")
        trace.append(f"{at:+8.0f} {t} " + " ".join(f"{k}={str(v)[:40]!r}" for k, v in msg.items() if k != "t"))
        if t == "text.append":
            if not body_seen:
                if msg["text"].strip() not in ("", ">"):
                    if out["first_segment"] is None:
                        out["first_segment"] = at
                    segments.append(msg["text"])
            else:
                if out["first_text"] is None:
                    out["first_text"] = at
                reply.append(msg["text"])
        elif t == "text.body":
            body_seen = True
            out["transcript"] = at
            out["transcript_text"] = msg["body"].strip().split("\n")[-1].lstrip("> ")
        elif t == "audio.play" and body_seen and play_stream is None:
            play_stream = int(msg["stream"])
            out["audio.play"] = at
        elif t == "audio.end" and play_stream is not None and msg.get("stream") == play_stream:
            out["audio.end"] = at
        elif t == "text.footer" and body_seen and msg["footer"] not in BUSY_FOOTERS and out["idle"] is None:
            out["idle"] = at
        elif t == "popup.show" and "catch that" in str(msg.get("text", "")):
            out["failed"] = msg["text"]
    out["segments"] = "".join(segments).strip()
    out["reply_text"] = "".join(reply).strip()
    out["play_stream"] = play_stream
    out["audio_frames"] = audio_frames
    out["audio_ms"] = audio_ms
    out["trace"] = trace
    return out


async def one_turn(client: SimClient, pcm: bytes, *, realtime: bool, timeout: float) -> dict[str, Any]:
    model = client.model
    mark = client.mark()
    sent_mark = len(model.sent_log)
    t_hold = time.monotonic()
    model.select_down()
    for _ in range(200):
        if model.capture is not None:
            break
        await asyncio.sleep(0.01)
    if model.capture is None:
        raise RuntimeError("push-to-talk did not start a capture (does the screen have ptt: hold?)")
    t_capture = time.monotonic()
    encoder = A.AdpcmEncoder()
    silence = b"\x00\x00" * (16000 * TRAILING_SILENCE_MS // 1000)
    for frame in frames_20ms(pcm + silence):
        client.mic_frame(frame, encoder)
        if realtime:
            await asyncio.sleep(0.02)
    model.select_up()
    t_release = time.monotonic()
    result: dict[str, Any] = {"hold_to_capture_ms": (t_capture - t_hold) * 1000.0,
                              "speech_ms": A.pcm_duration_ms(pcm)}
    played: float | None = None
    play_start: float | None = None
    deadline = t_release + timeout
    marks: dict[str, Any] = {}
    while time.monotonic() < deadline:
        marks = scan(client, mark, t_release)
        p = model.play
        if play_start is None and p is not None and p.started and p.stream == marks["play_stream"]:
            play_start = (time.monotonic() - t_release) * 1000.0    # 10 ms poll + 20 ms model tick resolution
        if marks["audio.end"] is not None and played is None and model.play is None:
            played = (time.monotonic() - t_release) * 1000.0
        if marks.get("failed") or (marks["idle"] is not None and (marks["audio.play"] is None or played is not None)):
            break
        await asyncio.sleep(0.01)
    else:
        marks = scan(client, mark, t_release)
        marks["timeout"] = True
    marks["played"] = played
    marks["play_start"] = play_start
    marks["reports"] = [m for m in model.sent_log[sent_mark:] if isinstance(m, dict) and m.get("t") == "ev.audio"]
    result.update(marks)
    return result


def fmt_ms(value: float | None) -> str:
    return f"{value:+8.0f} ms" if value is not None else "       -   "


def print_turn(n: int, r: dict[str, Any], verbose: bool = False) -> None:
    print(f"turn {n}: speech {r['speech_ms']:.0f} ms, hold->capture {r['hold_to_capture_ms']:.0f} ms"
          + ("  TIMEOUT" if r.get("timeout") else "") + (f"  FAILED: {r['failed']}" if r.get("failed") else ""))
    for key in MARKS:
        extra = ""
        if key == "transcript" and r.get("transcript_text"):
            extra = f'   "{r["transcript_text"]}"'
        print(f"  {key:<13}{fmt_ms(r.get(key))}{extra}")
    if r.get("reply_text"):
        text = r["reply_text"]
        print(f'  reply: "{text[:160]}{"..." if len(text) > 160 else ""}"')
    print(f"  audio: {r.get('audio_frames', 0)} frames, {r.get('audio_ms', 0.0):.0f} ms")
    if r.get("timeout") or r.get("failed") or verbose:
        reports = [m for m in r.get("reports", []) if m.get("t") == "ev.audio"]
        print("  trace (ms after release):")
        for line in r.get("trace", []):
            print("   ", line)
        if reports:
            print("  device audio reports:", "; ".join(
                f"{m.get('state')}@{m.get('played_ms')}/{m.get('buffered_ms')}" for m in reports[-12:]))


def summary(results: list[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key in MARKS:
        values = [r[key] for r in results if r.get(key) is not None]
        if values:
            out[key] = {"n": len(values), "median": statistics.median(values), "max": max(values)}
    return out


async def main_async(args: argparse.Namespace) -> int:
    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
    pcm = await question_audio(args)
    client = SimClient(args.uri, dev=args.dev)
    await client.connect()
    results: list[dict[str, Any]] = []
    try:
        await open_chat(client, args.app)
        for n in range(1, args.turns + 1):
            r = await one_turn(client, pcm, realtime=not args.fast, timeout=args.timeout)
            results.append(r)
            print_turn(n, r, verbose=args.verbose)
            if n < args.turns:
                await asyncio.sleep(args.pause)
    finally:
        await client.close()
    if len(results) > 1:
        print("summary (median / max over turns):")
        for key, s in summary(results).items():
            print(f"  {key:<13}{s['median']:8.0f} ms / {s['max']:8.0f} ms   (n={s['n']})")
    if args.json:
        Path(args.json).write_text(json.dumps({"turns": results, "summary": summary(results)}, indent=2),
                                   encoding="utf-8")
    bad = [r for r in results if r.get("timeout") or r.get("failed")]
    return 1 if bad or not results else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("uri", nargs="?", default="ws://localhost:8765")
    src = parser.add_mutually_exclusive_group()
    src.add_argument("--say", default="What is the capital of France?", help="question to render with piper")
    src.add_argument("--wav", help="16 kHz mono WAV with the question")
    src.add_argument("--tone", type=float, help="seconds of a 440 Hz tone instead of speech")
    parser.add_argument("--piper", help="piper executable (default PIPER_BIN)")
    parser.add_argument("--voice", help="piper voice .onnx (default PIPER_MODEL)")
    parser.add_argument("--app", default="chat")
    parser.add_argument("--dev", default="timeline-1")
    parser.add_argument("--turns", type=int, default=1)
    parser.add_argument("--pause", type=float, default=0.5, help="seconds between turns")
    parser.add_argument("--timeout", type=float, default=60.0, help="seconds to wait for a turn to finish")
    parser.add_argument("--fast", action="store_true", help="feed the question faster than real time")
    parser.add_argument("--json", help="write the marks to this file")
    parser.add_argument("--verbose", action="store_true", help="print every message of every turn")
    args = parser.parse_args(argv)
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    sys.exit(main())
